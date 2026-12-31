"""A weak `code.search` answer over MCP says which directories most of its places are in
(`weak_search.weak_search_note`)."""

from __future__ import annotations

from typing import Any

import pytest

from server.transport.lean_results import mcp_op_result
from server.transport.weak_search import weak_search_note

AUTH_AND_IDENTITY = (
    "Weak match; it may be the wrong area. Most places are under `server/auth/` and "
    "`server/identity/`. Search again with `path_prefix` set to one of them, look a name up "
    "with `loom_code_symbol`, or grep."
)
SPREAD = [f"server/{area}/{name}.py" for area in ("auth", "identity") for name in "ab"]
SPREAD += ["docs/c.md", "d.md"]


def _payload(paths: list[str], **fields: Any) -> dict[str, Any]:
    rows = [{"path": p, "start_line": 1, "end_line": 2, "body": "x = 1"} for p in paths]
    return {"results": rows, "retrieval_risk": "high", "abstain": False, **fields}


def _note(paths: list[str], *, path_prefix: str = "", **fields: Any) -> str:
    return weak_search_note(_payload(paths, **fields), path_prefix=path_prefix, names_symbol=True)


def test_the_note_names_the_directories_most_places_are_under() -> None:
    assert _note(SPREAD) == AUTH_AND_IDENTITY


def test_a_connection_that_does_not_list_the_symbol_tool_is_not_told_of_it() -> None:
    note = weak_search_note(_payload(SPREAD))
    assert note.endswith("Search again with `path_prefix` set to one of them, or grep.")


def test_one_directory_is_named_alone_and_cut_to_three_segments() -> None:
    note = _note([f"server/code/app/{name}/x.py" for name in "abc"])
    assert "are under `server/code/app/`. Search again with `path_prefix` set to it, " in note


def test_three_directories_that_hold_sixty_percent_are_enough_and_four_are_not() -> None:
    three = ["a/1", "b/1", "c/1", "d/1", "e/1"]
    assert "`a/`, `b/` and `c/`" in _note(three)
    assert _note([*three, "f/1"]) == ""


@pytest.mark.parametrize(
    "payload",
    [
        _payload(SPREAD, retrieval_risk="medium"),
        _payload(SPREAD, retrieval_risk="low"),
        _payload(SPREAD, retrieval_risk="abstain"),
        _payload(SPREAD, abstain=True),
        _payload(SPREAD[:2]),
        _payload(["a.py", "b.py", "c.py"]),  # the root is no directory to search in
        _payload([]),
        {},
    ],
)
def test_any_other_answer_says_nothing(payload: dict[str, Any]) -> None:
    assert weak_search_note(payload, names_symbol=True) == ""


@pytest.mark.parametrize("path_prefix", ["server/auth", "server/auth/", "server/auth/tokens/"])
def test_a_search_already_in_that_directory_is_not_sent_back_to_it(path_prefix: str) -> None:
    paths = [f"server/auth/tokens/{name}.py" for name in "abc"]
    assert _note(paths, path_prefix=path_prefix) == (
        "" if path_prefix.endswith("tokens/") else _note(paths)
    )


def test_directories_the_search_is_already_in_are_not_counted() -> None:
    tokens = [f"server/auth/tokens/{name}.py" for name in "abcde"]
    here = [f"server/auth/{name}.py" for name in "abc"]
    keys = [f"server/auth/keys/{name}.py" for name in "ab"]
    paths = [*tokens, *here, *keys]
    assert "`server/auth/tokens/` and `server/auth/`. " in _note(paths)
    narrowed = _note(paths, path_prefix="server/auth")
    assert "`server/auth/tokens/` and `server/auth/keys/`. " in narrowed
    assert _note([*tokens[:3], *here], path_prefix="server/auth") == ""  # half are not most


# ---- in the answer


def _answer(hint: tuple[str, str] | None = None, **arguments: Any) -> dict[str, Any]:
    sent = {"query": "q", **arguments}
    answer: dict[str, Any] = mcp_op_result(
        "code.search", _payload(SPREAD), sent, hint, toolset="coding"
    )
    return answer


@pytest.mark.parametrize("arguments", [{}, {"bodies": "auto"}, {"token_budget": 1}])
def test_both_shapes_of_the_answer_have_it(arguments: dict[str, Any]) -> None:
    """The places a budget leaves out still count in the spread."""
    assert _answer(**arguments)["search_note"] == AUTH_AND_IDENTITY


def test_an_explained_answer_is_the_ops_own() -> None:
    assert "search_note" not in _answer(explain=True)


def test_the_note_is_no_mentor_hint_and_leaves_one_in_place() -> None:
    """The plugin's hook repeats a `hint` to the agent and counts its `hint_code`."""
    assert not {"hint", "hint_code"} & _answer().keys()
    assert _answer(("tip", "Try X."))["hint"] == "Try X."
    assert _answer(("tip", "Try X."))["search_note"] == AUTH_AND_IDENTITY
