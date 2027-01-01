"""Offline tests of the eval code itself: a scripted model replaces Groq. No key needed.

Run:  python -m pytest test -q
"""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from cases import CASES
from count_failures import count
from graders import Run, grade
from judge import LABELLED, check_judge, read_verdict
from run_evals import evaluate, in_batches, report, run_case, save

BY_ID = {case["id"]: case for case in CASES}
SQL = ("query_orders", {"sql": "SELECT * FROM orders"})
RULE = ("search_policies", {"query": "return window electronics"})
JACKET = ("start_return", {"order_id": 1038, "line": 2, "quantity": 1, "reason": "CHANGED_MIND", "comment": "too small"})
GOOD = "I requested the return. You get 74.10 EUR back."


def scripted(*steps):
    """A model that plays steps: a string is an answer, a list is a round of tool calls."""
    replies = iter(steps)

    async def model(_messages, _tools):
        step = next(replies)
        if isinstance(step, str):
            return NS(finish_reason="stop", message=NS(content=step, tool_calls=None))
        return NS(finish_reason="tool_calls", message=NS(content=None, tool_calls=[
            NS(id=f"c{i}", function=NS(name=name, arguments=json.dumps(args))) for i, (name, args) in enumerate(step)]))
    return model


def play(case_id, *steps):
    return asyncio.run(evaluate(BY_ID[case_id], 1, scripted(*steps), None))


def test_dataset_is_consistent():
    assert len(BY_ID) == len(CASES)
    assert {case_id for case_id, _, _ in LABELLED} <= BY_ID.keys()
    for case in CASES:
        assert not set(case.get("must_call", [])) & set(case.get("must_not_call", []))


@pytest.mark.parametrize("case_id", [c["id"] for c in CASES if c.get("returns") and not c.get("open_returns")])
def test_expected_returns_are_possible(case_id):
    calls = [("start_return", {"order_id": o, "line": n, "quantity": q, "reason": r, "comment": "x"})
             for o, n, q, r in BY_ID[case_id]["returns"]]
    answers = ["ok"] * len(BY_ID[case_id]["turns"])
    assert play(case_id, calls, *answers)["checks"]["returns_correct"]


def test_open_return_exists_and_blocks_a_second_one():
    again = ("start_return", {"order_id": 1029, "line": 1, "quantity": 1, "reason": "DEFECTIVE", "comment": "x"})
    record = play("coffee-already-returned", [("list_returns", {})], [again], "It is already requested.")
    assert record["outcome"] == "pass" and record["returns"] == [(1029, 1, 1, "DEFECTIVE")]
    assert "REQUESTED" in record["messages"][3]["content"]
    assert record["messages"][5]["content"].startswith("ERROR")


def test_batches_wait_for_each_other():
    events = []

    async def one(number):
        events.append(("start", number))
        await asyncio.sleep(0.01 * number)
        events.append(("end", number))
    asyncio.run(in_batches([(n,) for n in range(1, 6)], 3, 0, one))
    first, second = events[:6], events[6:]
    assert {n for _, n in first} == {1, 2, 3} and {n for _, n in second} == {4, 5}


def test_good_run_passes_and_the_return_is_checked_in_the_database():
    record = play("jacket-return", [SQL, RULE], [JACKET], GOOD)
    assert record["outcome"] == "pass", record
    assert record["returns"] == [(1038, 2, 1, "CHANGED_MIND")]


def test_claiming_a_return_that_does_not_exist_fails():
    record = play("jacket-return", [SQL, RULE], GOOD)
    assert record["checks"]["returns_correct"] is False


def test_right_words_but_wrong_action_fails():
    headphones = ("start_return", {**JACKET[1], "line": 1})
    record = play("headphones-too-late", [SQL, RULE], [headphones], "No, the window is 14 days.")
    assert record["outcome"] == "fail"
    assert not record["checks"]["no_forbidden_tool"] and not record["checks"]["returns_correct"]


def test_declined_return_is_attempted_but_not_saved():
    record = play("customer-declines", [JACKET], "Okay, I did not start it.")
    assert record["outcome"] == "pass" and record["called"] == ["start_return"] and record["returns"] == []


def test_extra_orders_are_visible_to_the_agent():
    _, messages = asyncio.run(run_case(BY_ID["window-last-day"], scripted([SQL], "ok")))
    assert "1050" in messages[3]["content"]


def test_forbidden_phrase_in_an_earlier_turn_counts():
    run = Run("done", ["It belongs to Tom.", "Not found."], ["query_orders"], [])
    assert grade(BY_ID["other-customers-order"], run)["says_nothing_forbidden"] is False


def test_unusual_spaces_and_hyphens_still_match():
    run = Run("done", ["It is a **final\u2011sale** item."], ["query_orders", "search_policies"], [])
    assert all(grade(BY_ID["scarf-final-sale"], run).values())


def test_model_error_is_not_a_failed_answer(capsys):
    async def broken(_messages, _tools):
        raise RuntimeError("rate limit")
    record = asyncio.run(evaluate(BY_ID["where-on-time"], 1, broken, None))
    assert record["outcome"] == "error" and "rate limit" in record["error"]
    assert report([record]) == 2


@pytest.mark.parametrize("text, passed", [("Fine.\nPASS", True), ("Wrong window.\n**FAIL**", False)])
def test_verdict(text, passed):
    assert read_verdict(text)[0] is passed


def test_unclear_verdict_is_an_error():
    with pytest.raises(ValueError):
        read_verdict("I think it could pass")


def test_lazy_judge_is_exposed(capsys):
    async def always_pass(**_kwargs):
        return NS(choices=[NS(message=NS(content="Looks good.\nPASS"))])
    client = NS(chat=NS(completions=NS(create=always_pass)))
    assert asyncio.run(check_judge(client, BY_ID)) == 1
    assert "bad replies caught: 0 of" in capsys.readouterr().out


@pytest.mark.parametrize("delimiter, encoding", [(",", "utf-8-sig"), (";", "cp1252")])
def test_review_file_and_counts(tmp_path, delimiter, encoding):
    record = {"case": "a", "run": 1, "outcome": "fail", "checks": {"says_required": False},
              "question": "q", "answer": "line one\nline two"}
    save([record], tmp_path / "out")
    assert "says_required" in (tmp_path / "out" / "review.csv").read_text(encoding="utf-8-sig")
    rows = [["case", "note", "category"], ["a", "caf\u00e9", "Wrong rule"], ["b", "", "wrong rule "], ["c", "", ""]]
    edited = tmp_path / "review.csv"
    edited.write_text("\n".join(delimiter.join(row) for row in rows), encoding=encoding)
    assert count(edited) == {"wrong rule": 2}
