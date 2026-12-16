"""`rebase_sections`: a save's revision of the brief it read, replayed onto the head another
save wrote meanwhile, so both saves' history survives. Pure; no store."""

from __future__ import annotations

from server.memory.domain import session_brief as sb


def _brief(
    decisions: tuple[str, ...] = (),
    dead_ends: tuple[str, ...] = (),
    done: tuple[str, ...] = (),
    **state: object,
) -> sb.BriefSections:
    return sb.BriefSections(
        decisions=[sb.BriefDecision(what=w, why="w") for w in decisions],
        dead_ends=[sb.BriefDeadEnd(tried=t, why_not="n") for t in dead_ends],
        done=[sb.BriefDone(what=d) for d in done],
        **state,
    )


def _history(s: sb.BriefSections) -> tuple[list[str], list[str], list[str]]:
    return (
        [d.what for d in s.decisions],
        [d.tried for d in s.dead_ends],
        [d.what for d in s.done],
    )


def test_history_sections_keep_both_saves_additions_in_order() -> None:
    base = _brief(["keep the schema"], ["a trigger"], ["migrated"])
    head = _brief(["keep the schema", "theirs 1"], ["a trigger", "theirs 2"], ["migrated", "t3"])
    ours = _brief(["keep the schema", "ours 1"], ["a trigger", "ours 2"], ["migrated", "o3"])
    out = sb.rebase_sections(head, base, ours)
    assert _history(out) == (
        ["keep the schema", "theirs 1", "ours 1"],
        ["a trigger", "theirs 2", "ours 2"],
        ["migrated", "t3", "o3"],
    )


def test_a_missing_base_appends_every_item_of_ours() -> None:
    head = _brief(["theirs"], ["their dead end"], ["their done"])
    ours = _brief(["ours", "theirs"], ["our dead end"], ["our done"])
    out = sb.rebase_sections(head, None, ours)
    # An item both wrote is kept once, at the head's place.
    assert _history(out) == (
        ["theirs", "ours"],
        ["their dead end", "our dead end"],
        ["their done", "our done"],
    )


def test_files_constraints_and_pointers_union_with_ours_first() -> None:
    base = _brief()
    head = _brief(
        files=[sb.BriefFile(path="a.py", role="head"), sb.BriefFile(path="b.py")],
        constraints=["never merge on Friday"],
        pointers=["PR #12"],
    )
    ours = _brief(
        files=[sb.BriefFile(path="c.py"), sb.BriefFile(path="a.py/", role="ours")],
        constraints=["keep the API", "Never merge on Friday!"],
        pointers=["#99"],
    )
    out = sb.rebase_sections(head, base, ours)
    assert [(f.path, f.role) for f in out.files] == [
        ("c.py", ""),
        ("a.py/", "ours"),
        ("b.py", ""),
    ]
    assert out.constraints == ["keep the API", "Never merge on Friday!"]
    assert out.pointers == ["#99", "PR #12"]


def test_state_sections_take_ours_when_filled_else_the_heads() -> None:
    head = _brief(
        goal="their goal",
        status="their status",
        verification="their check",
        open_questions=["their question"],
        next_steps=["their step"],
    )
    filled = _brief(
        goal="our goal",
        status="our status",
        verification="our check",
        open_questions=["our question"],
        next_steps=["our step"],
    )
    out = sb.rebase_sections(head, _brief(), filled)
    assert (out.goal, out.status, out.verification) == ("our goal", "our status", "our check")
    assert (out.open_questions, out.next_steps) == (["our question"], ["our step"])
    empty = sb.rebase_sections(head, _brief(), _brief())
    assert (empty.goal, empty.status, empty.verification) == (
        "their goal",
        "their status",
        "their check",
    )
    assert (empty.open_questions, empty.next_steps) == (["their question"], ["their step"])


def test_the_client_summary_takes_ours_only_when_it_changed_from_base() -> None:
    base = _brief(client_summary="old", client_summary_at="t1")
    head = _brief(client_summary="theirs", client_summary_at="t2")
    kept = sb.rebase_sections(head, base, _brief(client_summary="old", client_summary_at="t1"))
    assert (kept.client_summary, kept.client_summary_at) == ("theirs", "t2")
    changed = sb.rebase_sections(head, base, _brief(client_summary="ours", client_summary_at="t3"))
    assert (changed.client_summary, changed.client_summary_at) == ("ours", "t3")


def test_caps_drop_the_oldest_history() -> None:
    cap = sb.LIST_CAPS["decisions"]
    head = _brief(tuple(f"theirs {i}" for i in range(cap)))
    ours = _brief(("ours 1", "ours 2"))
    out = sb.rebase_sections(head, None, ours)
    whats = [d.what for d in out.decisions]
    assert len(whats) == cap
    assert whats[:2] == ["theirs 2", "theirs 3"] and whats[-2:] == ["ours 1", "ours 2"]
