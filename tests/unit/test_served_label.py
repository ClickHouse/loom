"""server/memory/domain/served_label.py: the one label a printed memory line carries, its
served text, and the legend of a reply's labels."""

from __future__ import annotations

import json
import re

from server.memory.domain import memory_stage, served_label

UNDECIDED = "(undecided)"
SAID = "(undecided, said=assistant)"


def test_labels() -> None:
    assert served_label.label("undecided", "assistant") == SAID
    assert served_label.label("undecided", "mixed") == UNDECIDED
    assert served_label.label("undecided", "") == UNDECIDED
    assert served_label.label("decided", "assistant") == ""
    assert served_label.label("", "") == ""
    assert served_label.lead(SAID) == SAID + " "
    assert served_label.lead("") == ""


def test_out_of_date_wins() -> None:
    label = served_label.label("undecided", "assistant", out_of_date="renamed in a1b2")
    assert label == "(out of date: renamed in a1b2)"
    assert served_label.legend([label]) == ""


def test_legend_has_no_bare_separator() -> None:
    for marker, sentence in served_label.LEGEND_PARTS:
        assert "; " not in sentence and not sentence.endswith(".")
        word = marker.strip("(").split("=")[0]
        assert word in sentence, marker


def test_writer_clause() -> None:
    assert served_label.WRITER_CLAUSE in served_label.legend([SAID], writer_shown=True)
    assert served_label.WRITER_CLAUSE not in served_label.legend([SAID])
    # no said part, no clause
    assert served_label.WRITER_CLAUSE not in served_label.legend([UNDECIDED], writer_shown=True)


def test_legend_golden() -> None:
    full = served_label.legend([SAID, UNDECIDED])
    assert full == (
        "undecided: put forward, never decided; said=assistant: said by the assistant, adopted "
        "by no user turn; lines marked undecided are not rules: ask the user before acting on "
        "one."
    )
    writer = served_label.legend([SAID], writer_shown=True)
    plain = served_label.legend([UNDECIDED])
    assert plain == (
        "undecided: put forward, never decided; lines marked undecided are not rules: ask the "
        "user before acting on one."
    )
    assert (len(writer), len(full), len(plain)) == (226, 175, 111)
    assert served_label.legend(["", ""]) == ""


def test_text_drops_hedge_when_decided() -> None:
    value = (
        "Move CI caching to a Redis sidecar — floated by the assistant; the user said maybe later"
    )
    assert (
        served_label.text(value, "decided", json_text=False) == "Move CI caching to a Redis sidecar"
    )


def test_text_keeps_hedge_when_undecided() -> None:
    value = "Move CI caching to a Redis sidecar — floated by the assistant"
    assert served_label.text(value, "undecided", "preference", json_text=False) == value


def test_text_drops_proposed_verb() -> None:
    statement = "Pick a store. Proposed postgres because it is there."
    assert served_label.text(statement, "undecided", "decision", json_text=False) == (
        "Pick a store. Postgres because it is there."
    )
    assert served_label.text(statement, "undecided", "preference", json_text=False) == statement


def test_text_leaves_unstaged_rows() -> None:
    value = "notes — floated by the assistant"
    assert served_label.text(value, "", json_text=False) == value


def test_undecided_line_one_parenthetical() -> None:
    value = (
        "Move CI caching to a Redis sidecar — floated by the assistant; the user said maybe later"
    )
    line = served_label.lead(SAID) + served_label.text(
        value, "undecided", "decision", json_text=False
    )
    assert len(re.findall(r"\(", line)) == 1


def test_legend_once() -> None:
    full = served_label.legend([SAID])
    plain = served_label.legend([UNDECIDED])
    memories = f"{full}\n- a line"
    decisions = f"{plain}\n- another line."
    later = "the build passes; it ends in a period."
    assert served_label.legend_once([memories, decisions, later]) == [
        memories,
        "- another line.",
        later,
    ]
    # a later legend keeps only the parts no earlier one printed
    first, second = served_label.legend_once([plain, full])
    assert first == plain
    assert second == "said=assistant: said by the assistant, adopted by no user turn."


def test_text_serves_json_excerpts() -> None:
    # memory.set stores a string as JSON text; a search excerpt adds the key after it
    hedged = json.dumps("Pin exact versions — floated by the assistant") + " (#pin)"
    assert served_label.text(hedged, "decided", json_text=True) == '"Pin exact versions" (#pin)'
    assert served_label.text(hedged, "undecided", "preference", json_text=True) == hedged
    proposed = json.dumps("Proposed postgres because it is there.") + " (#store)"
    assert served_label.text(proposed, "undecided", "decision", json_text=True) == (
        '"Postgres because it is there." (#store)'
    )


def test_plain_text_opening_with_a_quote_is_no_json() -> None:
    """Fails when a decided row's plain text that opens with a quoted phrase is read as
    JSON: the hedge must be cut from its end and the rest left as written."""
    value = '"pnpm" for every package — floated by the assistant'
    assert served_label.text(value, "decided", json_text=False) == '"pnpm" for every package'


def test_served_json() -> None:
    cut = memory_stage.decided_value
    hedged = json.dumps("Redis sidecar — floated by the assistant")
    assert served_label.served_json(hedged, cut) == json.dumps("Redis sidecar")
    # a search excerpt: the JSON text, then the key
    assert (
        served_label.served_json(hedged + " (#k1)", cut) == json.dumps("Redis sidecar") + " (#k1)"
    )
    plain = json.dumps("use yarn")
    assert served_label.served_json(plain, cut) is plain
    assert served_label.served_json('{"a": "x, floated by the user"}', cut) == (
        '{"a": "x, floated by the user"}'
    )
    assert served_label.served_json("not json, floated by the user", cut) == "not json"
    assert served_label.served_json("2024 plan, floated by the user", cut) == "2024 plan"
    # a JSON text an excerpt cut short is served as it is
    assert served_label.served_json('"Redis sidecar, floated by the user', cut) == '"Redis sidecar'
    assert served_label.served_json("", cut) == ""


def test_scope_labels() -> None:
    scope = served_label.scope_label
    assert scope("session", here=True) == "(this session only)"
    assert scope("session", here=False, written="12 Dec") == "(applies to: session of 12 Dec)"
    assert scope("session", here=False) == "(applies to: another session)"
    assert scope("branch", here=True, branch="feat/x") == "(branch feat/x only)"
    assert scope("branch", here=False) == "(applies to one branch)"
    assert scope("person", here=True, owner_is_caller=True, owner="dana") == "(applies to you)"
    assert scope("person", here=False, owner="dana") == "(applies to dana)"
    assert scope("person", here=False) == "(applies to one person)"
    assert scope("everywhere", here=True) == ""


def test_label_precedence() -> None:
    """Out of date wins over the scope, and the scope over undecided."""
    here = served_label.scope_label("session", here=True)
    assert served_label.label("undecided", "assistant", scope=here) == here
    assert served_label.label("undecided", "", out_of_date="renamed", scope=here) == (
        "(out of date: renamed)"
    )
    # No legend part: the words explain themselves.
    assert served_label.legend([here]) == ""


def test_label_text_strips_parens_quotes_controls() -> None:
    owner = 'Dana (ops) "lead"\n[admin]\x07  x'
    shown = served_label.label_text(owner, 64)
    assert shown == "Dana ops lead admin x"
    label = served_label.scope_label("person", here=False, owner=owner)
    # The plugin's label lead reads up to the first closing parenthesis: there is one.
    assert re.fullmatch(r"\([^()]*\)", label)
    assert served_label.label_text("a" * 100, 64) == "a" * 64
    assert served_label.scope_label("person", here=False, owner="()") == "(applies to one person)"
