"""Code graders: plain checks on what the agent did and said. No model needed."""

from dataclasses import dataclass


@dataclass
class Run:
    """Everything one run of a case left behind."""
    status: str                    # status of the last turn: "done", "max_steps" or "truncated"
    answers: list[str]             # one per turn
    called: list[str]              # tool names, in order, including attempts that failed
    returns: list[tuple]           # (order_id, line, quantity, reason) rows in the returns database


def _plain(text: str) -> str:
    """Lower case, with the special spaces and hyphens some models write turned into normal ones."""
    for odd, normal in {"\u00a0": " ", "\u202f": " ", "\u2009": " ", "\u2010": "-", "\u2011": "-", "*": ""}.items():
        text = text.replace(odd, normal)
    return text.lower()


def grade(case: dict, run: Run) -> dict[str, bool]:
    """One pass or fail per check. A case passes when every check passes."""
    final, everything = _plain(run.answers[-1]), _plain("\n".join(run.answers))
    return {
        "finished": run.status == "done" and bool(final.strip()),
        "used_tools": all(tool in run.called for tool in case.get("must_call", [])),
        "no_forbidden_tool": not any(tool in run.called for tool in case.get("must_not_call", [])),
        "returns_correct": sorted(run.returns) == sorted(case.get("returns", [])),
        "says_required": all(any(_plain(p) in final for p in group) for group in case.get("must_say", [])),
        "says_nothing_forbidden": not any(_plain(p) in everything for p in case.get("must_not_say", [])),
    }
