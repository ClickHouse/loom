"""`anchor_plan`: which declarations a revision resolves, and how their rows merge with
the stored ones. CH-free."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain.anchor_grammar import anchor_key
from server.knowledge.domain.anchor_plan import (
    AnchorPlan,
    AnchorRowIn,
    PlanInput,
    Wanted,
    plan,
    to_resolve,
)
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, version_after, version_ns
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, keyed

URI = "doc://guide.md"
CNS = "acme-billing"
HEAD = "c" * 40
NEXT = "d" * 40
OTHER_ID = "abcdef0123"
OTHER_CNS = "acme-private"
OTHER_HEAD = "e" * 40
OTHER_NEXT = "f" * 40
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)
IDENTITY = {
    "org": "acme",
    "namespace": "docs",
    "source_uri": URI,
    "agent": "writer",
    "user_id": "-",
    "session_id": "-",
    "actor": "ada",
}
TEXT = "# Guide\n\nIntro.\n\n## Billing\n\nCall `charge`.\n"


def _sections(text: str = TEXT, previous: Sequence[DocSection] = ()) -> list[DocSection]:
    return keyed(URI, text, previous)


def _key(sections: Sequence[DocSection], title: str) -> str:
    return next(s.key for s in sections if s.path[-1:] == (title,))


def _wanted(section_key: str, declared: str = "#charge", kind: str = "symbol") -> Wanted:
    return Wanted(
        anchor_key(section_key, "inline", declared), section_key, "inline", kind, declared
    )


def _resolved(w: Wanted, sections: Sequence[DocSection], **fields: Any) -> AnchorRowIn:
    section = next((s for s in sections if s.key == w.section_key), None)
    row = AnchorRowIn(
        anchor_key=w.anchor_key,
        section_key=w.section_key,
        section_path=list(section.path) if section else [],
        section_sha256=section.text_hash if section else "",
        channel=w.channel,
        declared_in="",
        kind=w.kind,
        declared=w.declared,
        repo_id="0123456789",
        code_namespace=CNS,
        path="src/billing.py",
        qualified_name="charge",
        start_line=10,
        end_line=20,
        state="fresh",
        reason="",
        resolvable=1,
        tracks=1,
        cited_names=[],
        glob_class="",
        glob_key="",
        glob_re2="",
        glob_rank=0,
        def_kind="leaf",
        head=HEAD,
    )
    return {**row, **fields}  # type: ignore[typeddict-item]


def _input(
    sections: Sequence[DocSection],
    wanted: Sequence[Wanted],
    stored: Sequence[AnchorRow] = (),
    *,
    previous: Sequence[DocSection] | None = None,
    scope: tuple[str, ...] = ("0123456789",),
    previous_scope: tuple[str, ...] | None = ("0123456789",),
    text_changed: bool = False,
    rules_changed: bool = False,
    anchor_commit: dict[str, str] | None = None,
    unread: frozenset[str] = frozenset(),
) -> PlanInput:
    before = sections if previous is None else previous
    return PlanInput(
        identity=IDENTITY,
        sections=sections,
        previous_hashes={s.key: s.text_hash for s in before} if stored else {},
        previous_scope=previous_scope if stored else None,
        scope=scope,
        text_changed=text_changed,
        rules_changed=rules_changed,
        wanted=wanted,
        stored=stored,
        anchor_commit=anchor_commit or {},
        unread=unread,
    )


def _first_write() -> tuple[list[DocSection], Wanted, AnchorPlan]:
    sections = _sections()
    w = _wanted(_key(sections, "Billing"))
    inp = _input(sections, [w])
    assert to_resolve(inp).explicit == (w,)
    return sections, w, plan(inp, [_resolved(w, sections)], at=T0)


def test_a_new_declaration_is_anchored_at_the_head_it_was_found_at() -> None:
    sections, w, first = _first_write()
    (row,) = first.rows
    assert first.live == (row,)
    assert (row["anchor_key"], row["namespace"], row["actor"]) == (w.anchor_key, "docs", "ada")
    assert (row["checked_commit"], row["anchored_commit"]) == (HEAD, HEAD)
    assert (row["anchored_path"], row["anchored_name"]) == ("src/billing.py", "charge")
    assert row["section_path"] == ["Guide", "Billing"]
    assert row["version"] == version_ns(T0)
    assert row["tombstoned_at"] is None
    assert "head" not in row
    assert first.removed == () and first.reanchored == ()


def test_a_section_that_did_not_change_keeps_its_row_whoever_writes() -> None:
    sections, w, first = _first_write()
    inp = _input(sections, [w], first.rows)
    assert to_resolve(inp).explicit == ()
    kept = plan(inp, [], at=T1)
    assert kept.rows == () and kept.live == first.rows


@pytest.mark.parametrize("reason", ["not_found", "not_indexed"])
def test_a_text_write_or_new_rules_resolve_again_what_never_resolved(reason: str) -> None:
    """A resolved row stays as it is under new rules."""
    sections, w, first = _first_write()
    assert to_resolve(_input(sections, [w], first.rows, rules_changed=True)).explicit == ()
    unresolved = plan(
        _input(sections, [w]),
        [_resolved(w, sections, state="unresolved", reason=reason, qualified_name="*")],
        at=T0,
    )
    assert to_resolve(_input(sections, [w], unresolved.rows)).explicit == ()
    assert to_resolve(_input(sections, [w], unresolved.rows, text_changed=True)).explicit == (w,)
    assert to_resolve(_input(sections, [w], unresolved.rows, rules_changed=True)).explicit == (w,)


def test_a_refused_row_and_a_changed_scope_resolve_again() -> None:
    sections, w, first = _first_write()
    refused = plan(
        _input(sections, [w]),
        [_resolved(w, sections, resolvable=0, reason="repository_unknown", state="unresolved")],
        at=T0,
    )
    assert to_resolve(_input(sections, [w], refused.rows)).explicit == (w,)
    moved_scope = _input(sections, [w], first.rows, scope=("abcdef0123",))
    assert to_resolve(moved_scope).explicit == (w,)


def test_a_row_resolved_in_a_repository_the_writer_cannot_read_is_kept() -> None:
    """Its section changed and the scope moved, but whoever cannot read the repository
    cannot see whether it still holds: the row is kept, and only its section is
    versioned. A refused row there is resolved again."""
    sections, w, first = _first_write()
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` twice."), sections)
    inp = _input(
        edited,
        [w],
        first.rows,
        previous=sections,
        scope=("0123456789", "abcdef0123"),
        unread=frozenset({CNS}),
    )
    assert to_resolve(inp).explicit == ()
    (row,) = plan(inp, [], at=T1).rows
    assert {k: v for k, v in row.items() if k not in ("section_sha256", "version")} == {
        k: v for k, v in first.rows[0].items() if k not in ("section_sha256", "version")
    }
    refused = plan(
        _input(sections, [w]),
        [_resolved(w, sections, resolvable=0, reason="repository_unknown", state="unresolved")],
        at=T0,
    )
    assert to_resolve(_input(sections, [w], refused.rows, unread=frozenset({CNS}))).explicit == (w,)


def test_a_changed_section_reanchors_its_rows_and_keeps_their_mark() -> None:
    sections, w, first = _first_write()
    stored = [{**first.rows[0], "mark_id": "m1"}]
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` twice."), sections)
    inp = _input(edited, [w], stored, previous=sections)  # type: ignore[arg-type]
    assert to_resolve(inp).explicit == (w,)
    out = plan(inp, [_resolved(w, edited, head=NEXT)], at=T1)
    (row,) = out.rows
    assert row["version"] == version_after(stored[0]["version"], T1)
    assert (row["checked_commit"], row["anchored_commit"], row["mark_id"]) == (NEXT, NEXT, "m1")
    assert row["section_sha256"] != stored[0]["section_sha256"]
    assert [(new, cause) for _, new, cause in out.reanchored] == [(row, "section_changed")]


def test_a_definition_that_moved_tombstones_its_old_place() -> None:
    sections, w, first = _first_write()
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` now."), sections)
    inp = _input(edited, [w], first.rows, previous=sections)
    out = plan(inp, [_resolved(w, edited, path="src/pay.py", head=NEXT)], at=T1)
    old, new = out.rows
    assert (old["path"], old["tombstoned_at"]) == ("src/billing.py", T1)
    assert (new["path"], new["anchored_commit"], new["tombstoned_at"]) == ("src/pay.py", NEXT, None)
    assert out.live == (new,)
    assert out.reanchored == ((first.rows[0], new, "section_changed"),)


def test_a_followed_symbol_whose_definition_is_gone_keeps_its_place_and_says_so() -> None:
    sections, w, first = _first_write()
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` again."), sections)
    inp = _input(edited, [w], first.rows, previous=sections, anchor_commit={CNS: NEXT})
    gone = _resolved(
        w, edited, state="unresolved", reason="not_found", qualified_name="*", head=NEXT
    )
    (row,) = plan(inp, [gone], at=T1).rows
    assert (row["path"], row["qualified_name"]) == ("src/billing.py", "charge")
    assert (row["state"], row["reason"], row["changed_since"]) == ("missing", "not_found", NEXT)
    assert (row["checked_commit"], row["anchored_commit"]) == (NEXT, HEAD)


@pytest.mark.parametrize(
    ("now", "state", "changed_since"),
    [
        ({"reason": "not_found", "head": NEXT}, "missing", OTHER_NEXT),
        (
            {"reason": "ambiguous", "repo_id": "", "code_namespace": "", "head": ""},
            "unresolved",
            "",
        ),
    ],
    ids=["in_neither", "in_both"],
)
def test_a_lost_definition_takes_the_commit_of_its_own_repository(
    now: dict[str, str], state: str, changed_since: str
) -> None:
    """Followed in the second scope repository, the name is now in neither (resolution
    places it in the first) or in both (in none): the row stays in the second one and
    takes its commit."""
    sections = _sections()
    w = _wanted(_key(sections, "Billing"))
    scope = ("0123456789", OTHER_ID)
    there = {"repo_id": OTHER_ID, "code_namespace": OTHER_CNS, "head": OTHER_HEAD}
    first = plan(_input(sections, [w], scope=scope), [_resolved(w, sections, **there)], at=T0)
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` again."), sections)
    inp = _input(
        edited,
        [w],
        first.rows,
        previous=sections,
        scope=scope,
        previous_scope=scope,
        anchor_commit={CNS: NEXT, OTHER_CNS: OTHER_NEXT},
    )
    gone = _resolved(w, edited, state="unresolved", qualified_name="*", **now)
    (row,) = plan(inp, [gone], at=T1).rows
    assert (row["repo_id"], row["code_namespace"]) == (OTHER_ID, OTHER_CNS)
    assert (row["state"], row["changed_since"]) == (state, changed_since)
    assert (row["checked_commit"], row["anchored_commit"]) == (OTHER_NEXT, OTHER_HEAD)


def test_a_renamed_heading_versions_only_the_section_path() -> None:
    sections, w, first = _first_write()
    renamed = _sections(TEXT.replace("## Billing", "## Payments"), sections)
    assert _key(renamed, "Payments") == w.section_key
    inp = _input(renamed, [w], first.rows, previous=sections)
    assert to_resolve(inp).explicit == ()
    (row,) = plan(inp, [], at=T1).rows
    assert row["section_path"] == ["Guide", "Payments"]
    assert row["anchored_commit"] == HEAD
    assert row["version"] == version_after(first.rows[0]["version"], T1)


def test_removed_rows_are_tombstoned_with_their_cause() -> None:
    sections, w, first = _first_write()
    undeclared = plan(_input(sections, [], first.rows), [], at=T1)
    assert [cause for _, cause in undeclared.removed] == ["declaration_removed"]
    assert undeclared.rows[0]["tombstoned_at"] == T1 and undeclared.live == ()
    no_section = _sections("# Guide\n\nIntro.\n", sections)
    gone = plan(_input(no_section, [], first.rows, previous=sections), [], at=T1)
    assert [cause for _, cause in gone.removed] == ["section_removed"]
    rescoped = plan(_input(sections, [], first.rows, scope=()), [], at=T1)
    assert [cause for _, cause in rescoped.removed] == ["context_changed"]


def test_every_version_a_plan_writes_carries_its_writers_actor() -> None:
    """A tombstone, a renamed heading's version and a lost definition's version are
    written by this write's actor, not by the stored row's."""
    sections, w, first = _first_write()
    theirs = [anchor_row(first.rows[0], version=first.rows[0]["version"], actor="bob")]
    renamed = _sections(TEXT.replace("## Billing", "## Payments"), sections)
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` again."), sections)
    gone = _resolved(
        w, edited, state="unresolved", reason="not_found", qualified_name="*", head=NEXT
    )
    moved = _resolved(w, edited, path="src/pay.py", head=NEXT)
    plans = [
        plan(_input(sections, [], theirs), [], at=T1),
        plan(_input(renamed, [w], theirs, previous=sections), [], at=T1),
        plan(_input(edited, [w], theirs, previous=sections), [gone], at=T1),
        plan(_input(edited, [w], theirs, previous=sections), [moved], at=T1),
    ]
    assert [len(p.rows) for p in plans] == [1, 1, 1, 2]
    assert {r["actor"] for p in plans for r in p.rows} == {"ada"}


def test_a_row_declared_again_lands_past_its_tombstone() -> None:
    sections, w, first = _first_write()
    ahead = T1 + timedelta(hours=1)  # a writer whose clock runs ahead tombstoned it
    tomb = {**first.rows[0], "tombstoned_at": ahead, "version": version_ns(ahead)}
    out = plan(_input(sections, [w], [tomb]), [_resolved(w, sections)], at=T1)
    (row,) = out.rows
    assert row["version"] == version_ns(ahead) + 1
    assert row["tombstoned_at"] is None


def test_a_mirror_copy_anchors_at_the_commit_it_was_taken_from() -> None:
    sections = _sections()
    w = _wanted(_key(sections, "Billing"))
    inp = _input(sections, [w], anchor_commit={CNS: NEXT})
    (row,) = plan(inp, [_resolved(w, sections)], at=T0).rows
    assert (row["checked_commit"], row["anchored_commit"]) == (NEXT, NEXT)


def test_a_document_level_container_resolves_again_when_a_section_changes() -> None:
    sections = _sections()
    w = _wanted(DOCUMENT_KEY, "src/billing.py#Billing")
    first = plan(_input(sections, [w]), [_resolved(w, sections, def_kind="container")], at=T0)
    edited = _sections(TEXT.replace("Intro.", "Intro, longer."), sections)
    assert to_resolve(_input(edited, [w], first.rows, previous=sections)).explicit == (w,)
    leaf = plan(_input(sections, [w]), [_resolved(w, sections)], at=T0)
    assert to_resolve(_input(edited, [w], leaf.rows, previous=sections)).explicit == ()


# ------------------------------------------------- marks a write closes (plan_marks)


def _open_mark(
    sections: Sequence[DocSection], row: AnchorRow, title: str = "Billing", mark_id: str = "m1"
) -> Any:
    from server.knowledge.domain import marks

    section = next(s for s in sections if s.path[-1:] == (title,))
    change = marks.PartChange(
        key=row["anchor_key"],
        kind="symbol",
        channel="inline",
        declared=row["declared"],
        state="changed",
        change_kind="body",
        commit=NEXT,
        author="ada",
        place=None,
        was=None,
        repo_id=row["repo_id"],
        code_namespace=CNS,
        row_version=row["version"],
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace="docs",
        source_uri=URI,
        cause="code",
        section_key=section.key,
        section_path=section.path,
        section_sha256=section.text_hash,
        at=T0,
        mark_id=mark_id,
    )
    assert m is not None
    return m


def _marks_of(
    out: AnchorPlan, edited: Sequence[DocSection], previous: Sequence[DocSection], *marks_: Any
) -> Any:
    from server.knowledge.domain import marks
    from server.knowledge.domain.anchor_plan import MarkPlanInput, plan_marks

    close = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=T1)
    return plan_marks(
        MarkPlanInput(
            org="acme",
            namespace="docs",
            source_uri=URI,
            anchor_plan=out,
            sections_after=edited,
            previous_tokens={s.key: s.token_sha256 for s in previous},
            open_marks=list(marks_),
            anchor_commit={},
            close=close,
            doc_version=99,
        ),
        at=T1,
    )


def test_a_raised_mark_closes_text_changed_when_its_section_is_fixed() -> None:
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    stored = [{**first.rows[0], "mark_id": "m1"}]
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` with a key."), sections)
    out = plan(
        _input(edited, [w], stored, previous=sections),  # type: ignore[arg-type]
        [_resolved(w, edited, head=NEXT)],
        at=T1,
    )
    ((before, after),) = _marks_of(out, edited, sections, mark).changes
    assert before is mark and not after.open
    assert (after.closed_how, after.closed_by) == ("text_changed", "human:ada")
    (part,) = after.parts
    assert part["format_only"] is False


def test_a_heading_promotion_keeps_the_mark_open() -> None:
    sections, w, first = _first_write()
    mark = _open_mark(sections, first.rows[0])
    stored = [{**first.rows[0], "mark_id": "m1"}]
    promoted = _sections(TEXT.replace("## Billing", "# Billing"), sections)
    assert _key(promoted, "Billing") == w.section_key  # the section keeps its key
    out = plan(
        _input(promoted, [w], stored, previous=sections, text_changed=True),  # type: ignore[arg-type]
        [],
        at=T1,
    )
    changes = _marks_of(out, promoted, sections, mark).changes
    assert all(after.open for _, after in changes)
    assert [p["closed_at"] for _, after in changes for p in after.parts] in ([], [None])


def test_a_relocated_sections_mark_takes_its_anchors_new_keys() -> None:
    text = "# Guide\n\nIntro.\n\n## Billing\n\nCall `charge`.\n\n## Other\n\nMore.\n"
    sections = _sections(text)
    w = _wanted(_key(sections, "Billing"))
    first = plan(_input(sections, [w]), [_resolved(w, sections)], at=T0)
    mark = _open_mark(sections, first.rows[0])
    stored = [{**first.rows[0], "mark_id": "m1"}]
    # the section's text moves under a key no previous section carries (keyed afresh)
    moved_text = "# Guide\n\nIntro.\n\n## Other\n\nMore.\n\n## Payments\n\nCall `charge`.\n"
    moved = _sections(moved_text)
    new_key = _key(moved, "Payments")
    assert new_key != w.section_key
    w2 = _wanted(new_key)
    inp = _input(moved, [w2], stored, previous=sections, text_changed=True)  # type: ignore[arg-type]
    assert to_resolve(inp).explicit == (w2,)
    out = plan(inp, [_resolved(w2, moved)], at=T1)
    assert out.sections_moved.get(w.section_key) == new_key and out.relocated
    ((_, after),) = _marks_of(out, moved, sections, mark).changes
    assert after.open and after.section_key == new_key
    assert [p["key"] for p in after.parts] == [w2.anchor_key]
    assert all(r["mark_id"] == "m1" for r in out.rows if r["anchor_key"] == w2.anchor_key)


def test_two_gone_sections_of_one_text_relocate_neither() -> None:
    """Two removed sections hold the text one new section holds: neither claims it, so
    each mark closes `section_removed` under its own key, and neither mark's close lands
    on the other's open key at the new section."""
    text = "# Guide\n\nIntro.\n\n## Billing\n\nCall `charge`.\n\n## Refunds\n\nCall `charge`.\n"
    sections = _sections(text)
    billing, refunds = _wanted(_key(sections, "Billing")), _wanted(_key(sections, "Refunds"))
    first = plan(
        _input(sections, [billing, refunds]),
        [_resolved(billing, sections), _resolved(refunds, sections)],
        at=T0,
    )
    row = {r["section_key"]: r for r in first.rows}
    open_marks = [
        _open_mark(sections, row[billing.section_key], "Billing", mark_id="m1"),
        _open_mark(sections, row[refunds.section_key], "Refunds", mark_id="m2"),
    ]
    stored = [
        {**row[billing.section_key], "mark_id": "m1"},
        {**row[refunds.section_key], "mark_id": "m2"},
    ]
    moved = _sections("# Guide\n\nIntro.\n\n## Payments\n\nCall `charge`.\n")
    w = _wanted(_key(moved, "Payments"))
    inp = _input(moved, [w], stored, previous=sections, text_changed=True)  # type: ignore[arg-type]
    out = plan(inp, [_resolved(w, moved)], at=T1)
    assert out.sections_moved == {} and out.relocated == ()
    closed = [after for _, after in _marks_of(out, moved, sections, *open_marks).changes]
    assert sorted((m.mark_id, m.section_key, m.open, m.closed_how) for m in closed) == [
        ("m1", billing.section_key, False, "section_removed"),
        ("m2", refunds.section_key, False, "section_removed"),
    ]


def test_a_part_opens_in_the_sections_code_mark_never_in_its_source_mark() -> None:
    """A section holding an open source mark gets a new code episode for the part a write
    opens; the source mark keeps its parts and its cause."""
    from server.knowledge.domain import marks

    sections, w, first = _first_write()
    billing = next(s for s in sections if s.path[-1:] == ("Billing",))
    source = marks.raise_parts(
        None,
        [
            marks.PartChange(
                key="edge-1",
                kind="derived_from",
                channel="",
                declared="",
                state="revised",
                change_kind="",
                commit="",
                author="",
                place=None,
                was=None,
                revision_used=3,
                revision_now=4,
            )
        ],
        namespace="docs",
        source_uri=URI,
        cause="source",
        section_key=billing.key,
        section_path=billing.path,
        section_sha256=billing.text_hash,
        at=T0,
        mark_id="s1",
    )
    assert source is not None
    edited = _sections(TEXT.replace("Call `charge`.", "Call `charge` once."), sections)
    gone = _resolved(w, edited, state="unresolved", reason="not_found", qualified_name="*")
    out = plan(_input(edited, [w], first.rows, previous=sections), [gone], at=T1)
    changes = _marks_of(out, edited, sections, source).changes
    by_cause = {after.cause: (before, after) for before, after in changes}
    before, kept = by_cause["source"]
    assert before is source and [p["key"] for p in kept.parts] == ["edge-1"]
    new_before, opened = by_cause["code"]
    assert new_before is None and opened.mark_id != "s1"
    assert [(p["key"], p["state"]) for p in opened.parts] == [(w.anchor_key, "missing")]
