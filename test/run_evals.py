"""Run the eval cases against the real model and grade them.

    python test/run_evals.py                              every case once, 3 at a time, 3 s between batches
    python test/run_evals.py --parallel 1 --pause 10      one at a time, 10 s apart
    python test/run_evals.py --case where-lost            one case (repeat --case for more)
    python test/run_evals.py --runs 3                     every case three times
    python test/run_evals.py --judge                      also ask the LLM judge

Each run works on its own temporary copy of the shop, so data/ is never touched.
Traces are saved in test/results/<time>/ as each case finishes, and review.csv at the
end. Ctrl+C keeps the finished cases and still writes review.csv for them.
"""

import argparse
import asyncio
import csv
import json
import os
import sqlite3
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR.parent))  # so agent.py and friends can be imported

from dotenv import load_dotenv
from groq import APIError, AsyncGroq

import agent
import local_tools
from cases import CASES, EXTRA_ROWS
from graders import Run, grade
from judge import judge
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from setup_data import DEMO_TODAY, build


def build_shop(folder: Path) -> Path:
    """A fresh shop plus the extra orders for the window limits."""
    shop = build(folder / "shop.db")
    with closing(sqlite3.connect(shop)) as db, db:
        for table, rows in EXTRA_ROWS.items():
            db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    return shop


def read_returns(path: Path) -> list[tuple]:
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT order_id, line, quantity, reason FROM returns").fetchall()


async def run_case(case: dict, call_model: agent.ModelFn) -> tuple[Run, list[dict]]:
    """Play one conversation with the real tools. Returns what happened and the full trace."""
    customer = case.get("customer", "C-1")

    async def approve(name: str, _args: dict) -> bool:  # stands in for the customer's y or N
        return name == "start_return" and case.get("approve", True)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        shop, returns_db = build_shop(Path(tmp)), Path(tmp) / "returns.db"
        server = StdioServerParameters(
            command=sys.executable, args=[str(agent.HERE / "returns_server.py"), customer, str(shop), str(returns_db)])
        messages = [{"role": "system", "content": agent.SYSTEM.format(today=DEMO_TODAY)}]
        answers, called, status = [], [], ""
        async with Client(server) as mcp:
            for item in case.get("open_returns", []):
                if (made := await mcp.call_tool("start_return", item)).is_error:
                    raise RuntimeError(f"open_returns could not be created: {made.content}")
            toolbox = agent.Toolbox(mcp, (await mcp.list_tools()).tools, customer, approve)
            toolbox.local["query_orders"] = lambda sql: local_tools.query_orders(sql, customer, shop)
            for turn in case["turns"]:
                messages.append({"role": "user", "content": turn})
                result = await agent.run_agent(messages, toolbox, call_model, log=lambda _: None)
                status = result.status
                answers.append(result.answer)
                called += [name for name, _, _ in result.calls]
                if status != "done":
                    break
        return Run(status, answers, called, read_returns(returns_db)), messages


async def evaluate(case: dict, number: int, call_model: agent.ModelFn, judge_client: AsyncGroq | None) -> dict:
    """Run and grade one case. A failed model call is an "error", not a wrong answer by the agent."""
    record = {"case": case["id"], "run": number, "critical": case.get("critical", False),
              "expected": case["expected"], "question": " / ".join(case["turns"])}
    try:
        run, messages = await run_case(case, call_model)
        checks = grade(case, run)
        record |= {"answer": run.answers[-1], "called": run.called, "returns": run.returns, "messages": messages}
        if judge_client:
            checks["judge"], record["judge_reason"] = await judge(judge_client, case, run.answers[-1])
        record |= {"checks": checks, "outcome": "pass" if all(checks.values()) else "fail"}
    except Exception as exc:
        while isinstance(exc, BaseExceptionGroup):  # the MCP session may wrap the real cause
            exc = exc.exceptions[0]
        record |= {"outcome": "error", "error": f"{type(exc).__name__}: {exc}"}
    return record


def failed_checks(record: dict) -> str:
    return record.get("error") or ", ".join(name for name, ok in record["checks"].items() if not ok)


def save_trace(record: dict, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{record['case']}-{record['run']}.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")


def save(records: list[dict], folder: Path) -> None:
    for r in records:
        save_trace(r, folder)
    with open(folder / "review.csv", "w", newline="", encoding="utf-8-sig") as file:  # -sig so Excel reads it right
        writer = csv.writer(file)
        writer.writerow(["case", "run", "outcome", "failed_checks", "question", "answer", "note", "category"])
        for r in records:
            writer.writerow([r["case"], r["run"], r["outcome"], failed_checks(r),
                             r["question"], r.get("answer", ""), "", ""])


def report(records: list[dict]) -> int:
    """Print the summary. Exit code 1 if a critical case failed, 2 if some runs had errors, else 0."""
    for r in records:
        print(f"{r['outcome'].upper():5}  {r['case']} #{r['run']}  {failed_checks(r)[:200]}")
    count = {o: sum(r["outcome"] == o for r in records) for o in ("pass", "fail", "error")}
    print(f"\npassed {count['pass']} of {count['pass'] + count['fail']} graded runs, {count['error']} errors")
    critical = sorted({r["case"] for r in records if r["critical"] and r["outcome"] == "fail"})
    if critical:
        print("CRITICAL cases failed:", ", ".join(critical))
        return 1
    return 2 if count["error"] else 0


async def connect_groq() -> AsyncGroq:
    """A client whose key was checked, so a bad key stops here and not once per case."""
    load_dotenv(agent.HERE.parent / ".env")
    if not os.environ.get("GROQ_API_KEY"):
        sys.exit("GROQ_API_KEY is not set. Put it in the .env file of the parent folder.")
    client = AsyncGroq(max_retries=4)
    try:
        await client.models.list()  # free: uses no tokens
    except APIError as exc:
        sys.exit(f"Groq cannot be used: {exc}")
    return client


async def in_batches(jobs: list[tuple], size: int, pause: float, one: Callable[..., Awaitable[None]]) -> None:
    """Run `size` jobs together, wait until all are done, pause, then start the next batch."""
    for start in range(0, len(jobs), size):
        if start:
            print(f"      waiting {pause:g} s", flush=True)
            await asyncio.sleep(pause)
        await asyncio.gather(*(one(*job) for job in jobs[start:start + size]))


async def main(options: argparse.Namespace) -> int:
    client = await connect_groq()
    call_model = agent.groq_model()

    chosen = [c for c in CASES if not options.case or c["id"] in options.case]
    jobs = [(c, n) for c in chosen for n in range(1, options.runs + 1)]
    folder = TEST_DIR / "results" / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    finished: dict[tuple[str, int], dict] = {}

    async def one(case: dict, number: int) -> None:
        record = await evaluate(case, number, call_model, client if options.judge else None)
        save_trace(record, folder)  # now, so a run that is stopped keeps it
        finished[case["id"], number] = record
        print(f"[{len(finished)}/{len(jobs)}] {record['outcome'].upper():5} {case['id']} #{number}", flush=True)

    print(f"{len(jobs)} runs in batches of {options.parallel}. Each one prints a line when it finishes.", flush=True)
    try:
        await in_batches(jobs, options.parallel, options.pause, one)
    finally:  # also after Ctrl+C
        records = [finished[c["id"], n] for c, n in jobs if (c["id"], n) in finished]
        if records:
            save(records, folder)
            print(f"\n{len(records)} of {len(jobs)} runs finished. Summary:")
            code = report(records)
            print(f"traces: {folder}")
    return code


def seconds(text: str) -> float:
    if not 0 <= (number := float(text)) < float("inf"):
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def positive(text: str) -> int:
    if (number := int(text)) < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Evals for the order support agent")
    parser.add_argument("--case", action="append", choices=[c["id"] for c in CASES], metavar="ID")
    parser.add_argument("--runs", type=positive, default=1, help="how often to run each case")
    parser.add_argument("--parallel", type=positive, default=3, help="cases per batch; mind Groq's rate limit")
    parser.add_argument("--pause", type=seconds, default=3, help="seconds to wait between batches")
    parser.add_argument("--judge", action="store_true", help="also ask the LLM judge")
    try:
        sys.exit(asyncio.run(main(parser.parse_args())))
    except KeyboardInterrupt:
        sys.exit("Stopped before all runs finished.")
