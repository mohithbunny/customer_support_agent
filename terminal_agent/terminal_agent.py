#!/usr/bin/env python3
"""A small coding agent for the VS Code terminal, powered by Groq.

Setup:   pip install groq
         export GROQ_API_KEY=...        (PowerShell: $env:GROQ_API_KEY="...")
Run:     cd your-project && python path/to/agent.py
"""
import difflib
import json
import os
import subprocess
import sys
from pathlib import Path

import groq

MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
ROOT = Path.cwd().resolve()
SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
MAX_OUTPUT = 6000                                   # characters per tool result
MAX_HISTORY = int(os.getenv("AGENT_HISTORY", "20000"))  # characters, ~5k tokens
MAX_STEPS = 25
undo_stack = []          # (path, previous content or None)
auto_approve = False

SYSTEM = f"""You are a coding agent working in the project at {ROOT} on {sys.platform}.
Explore with list_files and search, and read a file before changing it.
Make small, exact edits with edit_file; use write_file for new files or full rewrites.
After changing code, run it or its tests to verify. Never claim something works unless you ran it.
Call one tool at a time. When the task is done, reply with a short summary."""


# ---------- helpers ----------
def safe(path):
    p = (ROOT / path).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise ValueError("path is outside the project folder")
    if p.name.startswith(".env"):
        raise ValueError(".env files are blocked to protect your secrets")
    return p


def walk(folder):
    for base, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for name in sorted(files):
            if not name.startswith(".env"):
                p = Path(base) / name
                if not p.is_symlink():
                    yield p


def clip(text):
    if len(text) <= MAX_OUTPUT:
        return text
    half = MAX_OUTPUT // 2
    return text[:half] + "\n...[truncated]...\n" + text[-half:]


def confirm(question):
    global auto_approve
    if auto_approve:
        return True
    answer = input(f"{question} [y]es / [n]o / [a]lways: ").strip().lower()
    if answer == "a":
        auto_approve = True
    return answer in ("y", "a")


def apply_change(p, new):
    old = p.read_text(encoding="utf-8") if p.exists() else None
    name = str(p.relative_to(ROOT))
    diff = difflib.unified_diff((old or "").splitlines(), new.splitlines(),
                                f"a/{name}", f"b/{name}", lineterm="")
    print()
    for line in diff:
        color = "32" if line.startswith("+") else "31" if line.startswith("-") else "0"
        print(f"\033[{color}m{line}\033[0m")
    if not confirm(f"Apply change to {name}?"):
        return "The user rejected this change. Ask what they want instead."
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(new, encoding="utf-8")
    undo_stack.append((p, old))
    return f"Saved {name}"


# ---------- tools ----------
def list_files(path="."):
    names = [str(p.relative_to(ROOT)) for p in walk(safe(path))]
    return "\n".join(names[:300]) or "(no files)"


def read_file(path, start=1, end=200):
    lines = safe(path).read_text(encoding="utf-8").splitlines()
    body = "\n".join(f"{i}| {l}" for i, l in enumerate(lines, 1) if start <= i <= end)
    return f"{path} ({len(lines)} lines)\n{body}"


def search(text, path="."):
    hits = []
    for p in walk(safe(path)):
        try:
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if text.lower() in line.lower():
                    hits.append(f"{p.relative_to(ROOT)}:{i}: {line.strip()[:200]}")
        except (UnicodeDecodeError, OSError):
            continue
        if len(hits) >= 80:
            break
    return "\n".join(hits[:80]) or "No matches"


def write_file(path, content):
    return apply_change(safe(path), content)


def edit_file(path, old_text, new_text):
    p = safe(path)
    current = p.read_text(encoding="utf-8")
    count = current.count(old_text) if old_text else 0
    if count != 1:
        return f"Error: old_text must match exactly once (matched {count}). Re-read the file."
    return apply_change(p, current.replace(old_text, new_text, 1))


def run_command(command):
    print(f"\n\033[33m$ {command}\033[0m")
    if not confirm("Run this command?"):
        return "The user refused to run this command."
    try:
        env = {k: v for k, v in os.environ.items() if k != "GROQ_API_KEY"}
        r = subprocess.run(command, shell=True, cwd=ROOT, env=env, text=True,
                           capture_output=True, timeout=120, errors="replace",
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "Command timed out after 120 seconds"
    output = r.stdout + r.stderr
    print(clip(output))
    return f"exit code {r.returncode}\n{output}"


def tool(fn, description, required, **props):
    return {"type": "function", "function": {
        "name": fn.__name__, "description": description,
        "parameters": {"type": "object", "required": required,
                       "properties": {k: {"type": v} for k, v in props.items()}}}}


FUNCTIONS = {f.__name__: f for f in
             (list_files, read_file, search, write_file, edit_file, run_command)}
TOOLS = [
    tool(list_files, "List project files", [], path="string"),
    tool(read_file, "Read lines of a file", ["path"], path="string", start="integer", end="integer"),
    tool(search, "Case-insensitive text search", ["text"], text="string", path="string"),
    tool(write_file, "Create or overwrite a file", ["path", "content"], path="string", content="string"),
    tool(edit_file, "Replace one exact, unique snippet (no line-number prefixes)",
         ["path", "old_text", "new_text"], path="string", old_text="string", new_text="string"),
    tool(run_command, "Run a shell command in the project folder", ["command"], command="string"),
]


# ---------- agent loop ----------
def compact(messages, budget=MAX_HISTORY):
    """Shrink old tool results, then drop old turns, to respect token limits."""
    def size():
        return len(json.dumps(messages))
    for m in messages[:-2]:
        if size() <= budget:
            return
        if m["role"] == "tool":
            m["content"] = "[old output removed; run the tool again if needed]"
    while size() > budget:
        turns = [i for i, m in enumerate(messages) if m["role"] == "user"]
        if len(turns) < 2:
            return
        del messages[turns[0]:turns[1]]


def execute(call):
    name = call.function.name
    try:
        args = json.loads(call.function.arguments or "{}")
        print(f"\033[36m● {name}\033[0m {str(args.get('path') or args.get('text') or '')}")
        return clip(str(FUNCTIONS[name](**args)))
    except Exception as e:          # report errors to the model so it can recover
        return f"Error: {type(e).__name__}: {e}"


def run_turn(client, messages):
    failures = 0
    budget = MAX_HISTORY
    for _ in range(MAX_STEPS):
        compact(messages, budget)
        try:
            response = client.chat.completions.create(
                model=MODEL, messages=messages, tools=TOOLS,
                temperature=0.2, max_completion_tokens=3000)
        except groq.BadRequestError as e:       # usually a malformed tool call
            failures += 1
            if failures > 2:
                raise
            print(f"(bad response, retrying: {e.status_code})")
            continue
        except groq.APIStatusError as e:
            if e.status_code == 413 and budget > 4000:
                budget //= 2
                continue
            raise
        msg = response.choices[0].message
        entry = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            entry["tool_calls"] = [c.model_dump() for c in msg.tool_calls]
        messages.append(entry)
        if msg.content:
            print(f"\n{msg.content}")
        if not msg.tool_calls:
            if response.choices[0].finish_reason == "length":
                print("(reply was cut off; type 'continue')")
            return
        for call in msg.tool_calls:
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": execute(call)})
    print("(step limit reached; type 'continue' to keep going)")


def repair(messages):
    """After Ctrl+C, give every unanswered tool call a result."""
    answered = {m.get("tool_call_id") for m in messages if m["role"] == "tool"}
    for m in list(messages):
        for c in m.get("tool_calls", []):
            if c["id"] not in answered:
                messages.append({"role": "tool", "tool_call_id": c["id"],
                                 "content": "Interrupted by user"})


def main():
    if not os.getenv("GROQ_API_KEY"):
        sys.exit("Set the GROQ_API_KEY environment variable first.")
    if os.name == "nt":
        os.system("")               # enable ANSI colors on Windows
    client = groq.Groq(max_retries=5, timeout=90)
    messages = [{"role": "system", "content": SYSTEM}]
    print(f"Agent ready | {MODEL} | {ROOT}\nCommands: /undo /clear /exit")
    while True:
        try:
            text = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text == "/exit":
            break
        if text == "/clear":
            del messages[1:]
            continue
        if text == "/undo":
            if not undo_stack:
                print("Nothing to undo")
                continue
            p, old = undo_stack.pop()
            p.unlink(missing_ok=True) if old is None else p.write_text(old, encoding="utf-8")
            print(f"Reverted {p.name}")
            messages.append({"role": "user", "content": f"(I undid your last change to {p.name}.)"})
            continue
        messages.append({"role": "user", "content": text})
        try:
            run_turn(client, messages)
        except KeyboardInterrupt:
            repair(messages)
            print("\n(interrupted)")
        except groq.APIError as e:
            repair(messages)
            print(f"Groq API error: {e}")


if __name__ == "__main__":
    main()