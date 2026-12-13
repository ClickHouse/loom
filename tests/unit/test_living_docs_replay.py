"""The release replay's offline parts: the decision rule in its order, the marginal top-ups,
the sampler's determinism, the label schema, the replay's fetch units, part ids and unit
rows, and the hidden-text and top-3 pass rules."""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench.living_docs_hidden import STAMPED_MIN
from bench.living_docs_hidden import score as hidden_score
from bench.living_docs_label import (
    FLOOR,
    LABEL_FIELDS,
    MARGINALS,
    Rate,
    decide,
    draw,
    fails,
    label_problems,
    read_jsonl,
    render,
    score,
    small_marginals,
    write_jsonl,
)
from bench.living_docs_replay import (
    UNIT_COLUMNS,
    Commit,
    Notes,
    Spec,
    Unit,
    diff_fields,
    part_id,
    plan_units,
    quiet_rules_watched,
    suppressed_rows,
    unit_row,
)
from bench.living_docs_search_replay import QUERIES_MAX, corpus_queries, reduction
from server.knowledge.domain.anchor_grammar import anchor_key
from server.knowledge.domain.sections import DOCUMENT_KEY

NO_SMALL: frozenset[str] = frozenset()
MARK_FIELDS = ("event", *LABEL_FIELDS)


def mark(i: int, channel: str, change_kind: str, repository: str = "lib") -> dict[str, Any]:
    return {
        "event": "opened",
        "mark_id": f"m{i:05d}",
        "repository": repository,
        "unit": "#1",
        "document": "repo-doc:abc:docs/a.md",
        "section": "A",
        "anchor": "Invoice.total",
        "channel": channel,
        "change_kind": change_kind,
        "def_kind": "leaf",
        "diff_url": "",
        "revs": "c1^..c1",
    }


def labels(
    channel: str, change_kind: str, real: int, noise: int, *, reasons: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """Uniform label rows of one cell: `real` real drift, then `noise` noise, whose reasons
    cycle through `reasons` (unrelated_body when none is given)."""
    cycle = reasons or ("unrelated_body",)
    rows = [
        mark(i, channel, change_kind) | {"top_up": [], "label": "real_drift"} for i in range(real)
    ]
    rows += [
        mark(real + i, channel, change_kind) | {"top_up": [], "label": "noise"}
        for i in range(noise)
    ]
    for i, r in enumerate(rows):
        r["reason"] = "real_api_change" if r["label"] == "real_drift" else cycle[i % len(cycle)]
    return rows


def passing_rest() -> list[dict[str, Any]]:
    """Every marginal but body and inline at 90 %, with FLOOR labels or more."""
    return [
        *labels("frontmatter", "signature", 27, 3),
        *labels("automatic", "signature", 27, 3),
        *labels("automatic", "missing", 27, 3),
    ]


def test_a_figure_fails_on_its_point_at_the_floor_and_on_its_upper_bound_below_it() -> None:
    assert fails(Rate(20, 30))  # 66.7 % with FLOOR labels
    assert not fails(Rate(21, 30))  # 70 % is the bar, not under it
    assert not fails(Rate(6, 10))  # 60 % on 10 labels: its upper bound is 80.6 %
    assert fails(Rate(3, 10))  # its upper bound is 55.8 %
    assert not fails(Rate(0, 0))


def test_body_is_decided_first_and_a_failing_body_leaves_the_channels() -> None:
    """Body at 50 % fails: body marks default to `label`, and inline, scored without its
    body labels, passes at 90 % where it would read 67 % with them."""
    rows = [*labels("inline", "body", 20, 20), *labels("inline", "signature", 27, 3)]
    rows += passing_rest()
    report = decide(rows, NO_SMALL)
    assert report["body_marks_default"] == "label"
    assert report["marginals"]["change_kind=body"]["fails"]
    inline = report["marginals"]["channel=inline"]
    assert (inline["k"], inline["n"], inline["fails"]) == (27, 30, False)
    assert report["fix_before_release"] == {}  # body is settled by its default, not a fix
    assert report["release"]


def test_a_failing_body_leaves_the_overall_figure_too() -> None:
    """Half the uniform draw is body marks at 40 %: with them the overall figure reads
    65 %; without them, as the channels are scored, it reads 90 % and the release ships
    with body marks labelled."""
    rows = labels("inline", "body", 60, 90)
    for channel, kind in (
        ("inline", "signature"),
        ("frontmatter", "signature"),
        ("frontmatter", "moved"),
        ("automatic", "signature"),
        ("automatic", "missing"),
    ):
        rows += labels(channel, kind, 27, 3)
    report = decide(rows, NO_SMALL)
    assert report["body_marks_default"] == "label"
    overall = report["overall"]
    assert (overall["k"], overall["n"], overall["fails"]) == (135, 150, False)
    assert report["fix_before_release"] == {}
    assert report["release"]


def test_a_passing_body_keeps_its_labels_in_the_channels() -> None:
    rows = [*labels("inline", "body", 36, 4), *labels("inline", "signature", 27, 3)]
    report = decide(rows + passing_rest(), NO_SMALL)
    assert report["body_marks_default"] == "demote"
    assert report["marginals"]["channel=inline"]["n"] == 70


def test_a_failing_channel_names_its_top_noise_reasons_and_stops_the_release() -> None:
    noisy = labels(
        "automatic", "signature", 15, 15, reasons=("renamed_only", "renamed_only", "formatting")
    )
    rows = [*labels("inline", "body", 36, 4), *labels("frontmatter", "moved", 27, 3), *noisy]
    rows += labels("frontmatter", "signature", 60, 0) + labels("inline", "missing", 27, 3)
    report = decide(rows, NO_SMALL)
    assert report["overall"]["fails"] is False
    assert report["fix_before_release"] == {"channel=automatic": ["renamed_only", "formatting"]}
    assert not report["release"]


def test_a_failing_channel_is_fixed_on_the_labels_it_was_scored_on_when_body_fails() -> None:
    """Body fails on 20 unrelated_body labels: inline, scored without them at 50 %, names
    its own renamed_only noise, not the body noise that outnumbers it."""
    rows = labels("inline", "body", 20, 20)
    rows += labels("inline", "signature", 15, 15, reasons=("renamed_only",))
    report = decide(rows + passing_rest(), NO_SMALL)
    assert report["body_marks_default"] == "label"
    inline = report["marginals"]["channel=inline"]
    assert (inline["k"], inline["n"], inline["fails"]) == (15, 30, True)
    assert report["fix_before_release"] == {"channel=inline": ["renamed_only"]}


def test_the_release_needs_the_overall_figure_at_seventy_percent_whatever_the_count() -> None:
    """Six rows at 50 %: every marginal is small and its upper bound clears 70 %, so the
    overall figure alone stops the release, and names what to fix."""
    rows = labels("inline", "body", 3, 3, reasons=("docstring",))
    report = decide(rows, small_marginals(rows))
    assert not any(m["fails"] for m in report["marginals"].values())
    assert report["overall"]["fails"]
    assert report["fix_before_release"] == {"overall": ["docstring"]}
    assert not report["release"]
    printed = render(report | {"diagnostics": {}, "busy_repositories": {}, "unlabelled": 0})
    assert "  - `overall`: top noise reasons docstring." in printed


def test_a_small_marginal_fails_only_on_its_upper_bound() -> None:
    rows = [*labels("inline", "body", 36, 4), *passing_rest(), *labels("inline", "moved", 6, 4)]
    small = frozenset({"change_kind=moved"})
    assert not decide(rows, small)["marginals"]["change_kind=moved"]["fails"]
    rows = [*labels("inline", "body", 36, 4), *passing_rest(), *labels("inline", "moved", 3, 7)]
    report = decide(rows, small)
    moved = report["marginals"]["change_kind=moved"]
    assert moved["small"] and moved["fails"]
    assert "change_kind=moved" in report["fix_before_release"]


def test_an_unlabelled_row_holds_the_release() -> None:
    rows = [*labels("inline", "body", 36, 4), *passing_rest()]
    rows[0] = rows[0] | {"label": "", "reason": ""}
    report = decide(rows, NO_SMALL)
    assert not report["complete"] and not report["release"]


def replay_marks() -> list[dict[str, Any]]:
    """400 inline body marks, 40 frontmatter moved, 40 automatic signature, 12 inline
    missing (a small marginal), and a closed row that is never drawn."""
    cells = [("inline", "body", 400), ("frontmatter", "moved", 40)]
    cells += [("automatic", "signature", 40), ("inline", "missing", 12)]
    out: list[dict[str, Any]] = []
    for channel, kind, n in cells:
        out += [mark(len(out) + i, channel, kind) for i in range(n)]
    return out + [mark(len(out), "inline", "body") | {"event": "closed"}]


def test_top_ups_bring_each_marginal_to_the_floor_and_never_count_overall() -> None:
    marks = replay_marks()
    rows = draw(marks, 100, seed=7)
    ids = [r["mark_id"] for r in rows]
    assert len(ids) == len(set(ids)) and marks[-1]["mark_id"] not in ids
    assert sum(1 for r in rows if not r["top_up"]) == 100
    assert small_marginals(marks) == {"change_kind=missing"}
    for field, value in MARGINALS:
        key = f"{field}={value}"
        held = [r for r in rows if r[field] == value and (not r["top_up"] or key in r["top_up"])]
        in_replay = sum(1 for m in marks[:-1] if m[field] == value)
        assert len(held) >= min(FLOOR, in_replay), key
        assert all(r[field] == value for r in rows if key in r["top_up"])
    # frontmatter and moved are the same 40 marks: one label serves both top-ups
    assert any(len(r["top_up"]) == 2 for r in rows)
    # the small marginal is labelled whole
    assert sum(1 for r in rows if r["change_kind"] == "missing") == 12


def test_the_same_seed_draws_the_same_rows_and_another_seed_others() -> None:
    marks = replay_marks()
    assert draw(marks, 100, seed=7) == draw(list(reversed(marks)), 100, seed=7)
    assert draw(marks, 100, seed=7) != draw(marks, 100, seed=8)


def test_a_drawn_row_is_one_a_person_fills_and_the_schema_refuses_the_rest() -> None:
    row = draw(replay_marks(), 1, seed=1)[0]
    assert set(row) == {*LABEL_FIELDS, "top_up", "label", "reason"}
    assert label_problems([row]) == []
    assert label_problems([row | {"label": "real_drift", "reason": "real_api_change"}]) == []
    assert label_problems([row | {"label": "noise", "reason": "other"}]) == []
    bad = [
        {k: v for k, v in row.items() if k != "anchor"},
        row | {"label": "stale"},
        row | {"label": "real_drift", "reason": "docstring"},
        row | {"reason": "formatting"},
    ]
    problems = label_problems(bad)
    assert [p.split(":")[0] for p in problems] == ["row 1", "row 2", "row 3", "row 4"]
    assert "no anchor" in problems[0]


def test_a_repository_past_one_mark_per_pull_request_at_p95_is_named_with_its_noise(
    tmp_path: Path,
) -> None:
    rows = [*labels("inline", "body", 36, 4), *passing_rest()]
    for r in rows[30:40]:
        r |= {"repository": "mono", "label": "noise", "reason": "formatting"}
    write_jsonl(tmp_path / "labels.jsonl", rows)
    write_jsonl(tmp_path / "marks.jsonl", ({f: r[f] for f in MARK_FIELDS} for r in rows))
    with (tmp_path / "per_unit.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=UNIT_COLUMNS, restval=0)
        w.writeheader()
        # (marks, parts): mono's busy units open 3 and 4 marks; lib's 5 parts are one mark,
        # and its pushed series is no pull request
        units = [("mono", 0, 0, "squash")] * 18 + [("mono", 3, 9, "merge")]
        units += [("mono", 4, 12, "squash"), ("lib", 0, 0, "merge"), ("lib", 1, 5, "squash")]
        for repo, marks, parts, kind in [*units, ("lib", 9, 9, "push")]:
            w.writerow({"repository": repo, "kind": kind, "marks": marks, "parts": parts})
    report = score(tmp_path)
    assert report["busy_repositories"] == {"mono": ["formatting"]}
    assert report["marks_per_pull_request"]["mono"]["marks"]["p95"] == 3.0
    assert report["marks_per_pull_request"]["lib"]["marks"]["p95"] == 1.0
    text = render(report)
    assert "- mono: 3.0 marks per merged pull request at p95; noise formatting." in text
    assert "| def_kind=leaf | 111/130 = 85.4% (" in text  # a diagnostic, with its interval
    assert "| inline x body | 30/40 = 75.0% (" in text


def test_the_printed_score_lists_what_to_fix_and_the_suppressed_shares_with_intervals() -> None:
    report = decide([*labels("inline", "body", 36, 4), *passing_rest()], NO_SMALL) | {
        "fix_before_release": {"change_kind=missing": ["docstring", "formatting"]},
        "diagnostics": {},
        "busy_repositories": {},
        "unlabelled": 0,
        "suppressed": {"all": Rate(1, 10).as_dict(), "doc_only": Rate(1, 4).as_dict()},
    }
    text = render(report)
    assert "- Fix before the release, then replay again:" in text
    assert "  - `change_kind=missing`: top noise reasons docstring, formatting." in text
    assert "| doc_only | 1/4 = 25.0% (" in text
    assert "| all | 1/10 = 10.0% (" in text


def test_a_part_keeps_its_id_when_its_section_relocates_and_its_anchor_is_re_keyed() -> None:
    episode = SimpleNamespace(mark_id="m-1")
    part = {"key": "a1", "channel": "inline", "declared": "Invoice", "opened_at": "t0"}
    pid = part_id(episode, part)
    assert pid.startswith("m-1/")
    assert part_id(episode, part | {"key": "a2"}) == pid
    assert part_id(episode, part | {"channel": "frontmatter"}) != pid
    assert part_id(episode, part | {"opened_at": "t1"}) != pid


def test_a_unit_counts_the_marks_it_opened_once_per_section_and_its_parts_apart() -> None:
    """Three names one section cites change: one mark of three parts. A part added to a
    mark open before is a part, not a mark."""
    unit = Unit("tip", "base", "squash", 1, "#9")
    opened = [
        {"event": "opened", "mark_id": "new/1", "channel": "inline"},
        {"event": "opened", "mark_id": "new/2", "channel": "inline"},
        {"event": "opened", "mark_id": "new/3", "channel": "automatic"},
        {"event": "opened", "mark_id": "old/2", "channel": "frontmatter"},
        {"event": "closed", "mark_id": "gone/1", "channel": "inline"},
    ]
    row = unit_row("lib", unit, opened, before={"old/1", "gone/1"})
    assert set(row) == set(UNIT_COLUMNS)
    assert (row["marks"], row["inline"], row["automatic"], row["frontmatter"]) == (1, 1, 1, 0)
    assert (row["parts"], row["closed"]) == (4, 1)


def test_a_restarted_unit_keeps_the_quiet_rule_changes_its_first_attempt_noted(
    tmp_path: Path,
) -> None:
    """The notes file outlives the attempt that wrote it; a change noted again is one row."""
    note = {"change_id": "c1", "anchor": "Invoice", "rule": "doc_only", "commit": "tip"}
    notes = Notes()
    notes.add(note)  # a baseline's note goes nowhere
    assert list(tmp_path.iterdir()) == []
    notes.path = tmp_path / "suppressed.lib.0.jsonl"
    notes.add(note)
    restarted = Notes()
    restarted.path = notes.path
    restarted.add(note)
    restarted.add(note | {"change_id": "c2", "rule": "member_only"})
    noted = read_jsonl(notes.path)
    assert len(noted) == 3
    spec = Spec("lib", "https://github.com/o/n", "")
    rows = suppressed_rows(spec, Unit("tip", "base", "push", 2, ""), noted)
    assert [(r["change_id"], r["rule"]) for r in rows] == [
        ("c1", "doc_only"),
        ("c2", "member_only"),
    ]
    assert rows[0]["revs"] == "base..tip"
    assert rows[0]["diff_url"] == "https://github.com/o/n/compare/base...tip"


def invoice_row(section_key: str = DOCUMENT_KEY, **fields: Any) -> Any:
    """A frontmatter anchor row of `Invoice` in billing.py, declared in docs/a.md."""
    return {
        "org": "o",
        "code_namespace": "code-lib",
        "path": "billing.py",
        "qualified_name": "billing::Invoice",
        "namespace": "code-lib",
        "source_uri": "repo-doc:r:docs/a.md",
        "anchor_key": anchor_key(section_key, "frontmatter", "Invoice"),
        "declared": "Invoice",
        "channel": "frontmatter",
        "section_key": section_key,
    } | fields


def quiet_engine(**fields: Any) -> Any:
    """The anchor engine's state the quiet rules and their notes read."""
    counts = SimpleNamespace(doc_only=0, member_only=0)
    return SimpleNamespace(counts=counts, cns="code-lib", head="tip", **fields)


@pytest.fixture
def notes(tmp_path: Path) -> Notes:
    """The notes of a unit in progress."""
    out = Notes()
    out.path = tmp_path / "suppressed.lib.0.jsonl"
    return out


def noted(notes: Notes) -> list[tuple[str, str]]:
    """(document, rule) of each change in `notes`, as suppressed.jsonl lists them."""
    assert notes.path is not None
    held = read_jsonl(notes.path) if notes.path.exists() else []
    spec = Spec("lib", "https://github.com/o/n", "")
    rows = suppressed_rows(spec, Unit("tip", "base", "push", 1, ""), held)
    return sorted((r["document"], r["rule"]) for r in rows)


async def test_two_documents_declaring_one_anchor_note_a_quiet_change_each(notes: Notes) -> None:
    """A frontmatter declaration has one anchor key in every document that makes it."""
    from server.knowledge.app.anchor_subject import DocumentAnchors

    row = invoice_row(doc_blind_hash="h1")
    link = SimpleNamespace(
        path="billing.py", qualified_name="billing::Invoice", checked_doc_blind_hash="h1"
    )
    with quiet_rules_watched(notes):
        for uri in ("repo-doc:r:docs/a.md", "repo-doc:r:docs/b.md"):
            r = row | {"source_uri": uri}
            assert await DocumentAnchors._quiet_change(quiet_engine(), r, link)
    assert noted(notes) == [
        ("repo-doc:r:docs/a.md", "doc_only"),
        ("repo-doc:r:docs/b.md", "doc_only"),
    ]


async def test_a_container_whose_uncited_members_changed_is_noted_member_only(
    notes: Notes,
) -> None:
    """Only `tax` changed in Invoice: a.md's section cites `total` alone and is noted
    `member_only`; b.md's cites `tax`, so its change is no quiet one."""
    from server.knowledge.app.anchor_subject import DocumentAnchors

    async def defs(*_: str) -> list[Any]:
        return [SimpleNamespace(member_prints=(("total", "p1"), ("tax", "p2")))]

    engine = quiet_engine(files=SimpleNamespace(defs=defs))
    row = invoice_row(def_kind="container", own_hash="o1", doc_blind_hash="h1")
    row |= {"baseline_commit": "", "anchored_commit": "c0"}
    row |= {"anchored_path": "billing.py", "anchored_name": "billing::Invoice"}
    link = SimpleNamespace(
        path="billing.py",
        qualified_name="billing::Invoice",
        checked_doc_blind_hash="h2",
        checked_own_hash="o1",
        checked_member_prints=(("total", "p1"), ("tax", "p3")),
    )
    with quiet_rules_watched(notes):
        assert await DocumentAnchors._quiet_change(engine, row | {"cited_names": ["total"]}, link)
        cites_tax = row | {"source_uri": "repo-doc:r:docs/b.md", "cited_names": ["tax"]}
        assert not await DocumentAnchors._quiet_change(engine, cites_tax, link)
    assert noted(notes) == [("repo-doc:r:docs/a.md", "member_only")]


def test_a_companion_row_is_noted_when_its_document_row_raises_its_move(notes: Notes) -> None:
    """A frontmatter file anchor's section row raises only `changed`: its move, which the
    document row raises, is noted `companion`; a row back to fresh, or a muted row's move,
    would raise nothing on its own and is not noted."""
    from server.knowledge.app.anchor_subject import DocumentAnchors

    row = invoice_row("s1", kind="file", qualified_name="", tracks=1, resolvable=1)
    row |= {"mark_id": "", "state": "fresh"}
    cases = {"a.md": ("moved", None), "b.md": ("fresh", None), "c.md": ("moved", "t0")}
    with quiet_rules_watched(notes):
        for doc, (state, muted_at) in cases.items():
            r = row | {"source_uri": f"repo-doc:r:docs/{doc}", "muted_at": muted_at}
            new = {"state": state, "path": "billing/invoice.py", "qualified_name": ""}
            assert DocumentAnchors.part_change(quiet_engine(), r, new, None) is None
    assert noted(notes) == [("repo-doc:r:docs/a.md", "companion")]


@pytest.mark.parametrize(
    "url",
    ["https://github.com/o/n.git", "git@github.com:o/n.git", "ssh://git@github.com/o/n"],
)
def test_a_github_remote_in_any_form_links_its_diffs(url: str) -> None:
    assert diff_fields(url, "", "c1") == {
        "diff_url": "https://github.com/o/n/commit/c1",
        "revs": "c1^..c1",
    }


def test_another_host_has_no_link_and_the_labeller_diffs_revs_in_the_clone() -> None:
    assert diff_fields("https://git.example.org/o/n.git", "b", "t") == {
        "diff_url": "",
        "revs": "b..t",
    }


def commit(sha: str, subject: str, *, parents: int = 1, email: str = "a@x", t: int = 0) -> Commit:
    return Commit(sha, tuple(f"{sha}^{i}" for i in range(parents)), t, email, subject)


def test_fetch_units_are_pull_requests_or_series_pushed_together() -> None:
    commits = [
        commit("c0", "Initial", parents=0),
        commit("c1", "Merge pull request #7 from a/b", parents=2),
        commit("c2", "Fix a typo (#8)"),
        commit("c3", "Release notes", t=5),
        commit("c4", "Bump version", t=5),
        commit("c5", "Hotfix", t=6),
        commit("c6", "Merge branch 'x'", parents=2),
    ]
    units = plan_units(commits)
    assert [(u.name, u.kind, u.commits, u.base) for u in units] == [
        ("#7", "merge", 1, "c1^0"),
        ("#8", "squash", 1, "c2^0"),
        ("c4", "push", 2, "c3^0"),
        ("c5", "push", 1, "c5^0"),
        ("c6", "merge", 1, "c6^0"),
    ]
    assert Counter(u.kind for u in units) == {"merge": 2, "squash": 1, "push": 2}


def hidden_run(
    tmp_path: Path,
    passage_labels: Sequence[str],
    *,
    scan_flag: bool = False,
    html: int = 300,
    stamped: int = STAMPED_MIN,
) -> dict[str, Any]:
    """The hidden-text score of the planned corpus (but `html` HTML documents and `stamped`
    stamped scans), with a flagged DOCX passage per label and, when asked, a flag on a scan."""
    plan = {"docx": 400, "html": html, "pdf": 300}
    docs = [
        {"path": f"{kind}/{i}", "kind": kind, "corpus": "c"}
        | {"scan": kind == "pdf" and i < 100, "stamped": kind == "pdf" and i < stamped}
        | {"checked": True, "flags": 0, "error": ""}
        for kind, n in plan.items()
        for i in range(n)
    ]
    flags = [
        {"flag_id": f"docx/{i}#b1", "path": f"docx/{i}", "kind": "docx", "scan": False}
        | {"reason": "white_text", "place": "run", "text": "x"}
        for i in range(len(passage_labels))
    ]
    write_jsonl(
        tmp_path / "hidden_labels.jsonl",
        [f | {"label": x} for f, x in zip(flags, passage_labels, strict=True)],
    )
    if scan_flag:
        flags.append(
            flags[0] | {"flag_id": "pdf/0#b1", "path": "pdf/0", "kind": "pdf", "scan": True}
        )
    write_jsonl(tmp_path / "documents.jsonl", docs)
    write_jsonl(tmp_path / "flags.jsonl", flags)
    return hidden_score(tmp_path)


def test_hidden_text_passes_at_half_a_percent_on_the_planned_corpus_fully_labelled(
    tmp_path: Path,
) -> None:
    one_in_200 = ["visible"] + ["hidden"] * 199
    assert hidden_run(tmp_path, one_in_200)["passes"]
    assert not hidden_run(tmp_path, ["visible"] * 2 + ["hidden"] * 198)["passes"]
    unlabelled = hidden_run(tmp_path, ["", *one_in_200[1:]])
    assert unlabelled["unlabelled"] == 1 and not unlabelled["passes"]
    off_plan = hidden_run(tmp_path, one_in_200, html=299)
    assert not off_plan["corpus"]["as_planned"] and not off_plan["passes"]
    few_stamped = hidden_run(tmp_path, one_in_200, stamped=STAMPED_MIN - 1)
    assert few_stamped["corpus"]["stamped"] == STAMPED_MIN - 1
    assert not few_stamped["corpus"]["as_planned"] and not few_stamped["passes"]


def test_a_flag_on_a_scan_fails_the_hidden_text_run(tmp_path: Path) -> None:
    report = hidden_run(tmp_path, ["hidden"] * 200, scan_flag=True)
    assert report["scan_flags"] == 1 and not report["passes"]


def test_the_top3_reduction_is_the_part_of_the_marked_share_that_served_marks_removed() -> None:
    assert reduction(Rate(10, 30), Rate(6, 30)) == pytest.approx(0.4)
    assert reduction(Rate(10, 30), Rate(12, 30)) == pytest.approx(-0.2)
    assert reduction(Rate(0, 30), Rate(0, 30)) is None  # nothing marked to remove
    assert reduction(Rate(0, 0), Rate(0, 0)) is None


def test_corpus_queries_are_each_repositorys_distinct_terms_capped_and_drawn_by_seed() -> None:
    docs = [
        {"repository": "b", "headings": [" Setup ", ""], "names": ["Invoice.total"]},
        {"repository": "b", "headings": ["Setup"], "names": []},
        {"repository": "a", "headings": [f"h{i:03d}" for i in range(600)], "names": []},
    ]
    queries = corpus_queries(docs, seed=7)
    assert len(queries) == QUERIES_MAX + 2
    assert len(set(queries[:QUERIES_MAX])) == QUERIES_MAX
    assert all(q.startswith("h") for q in queries[:QUERIES_MAX])
    assert queries[QUERIES_MAX:] == ["Invoice.total", "Setup"]
    assert corpus_queries(list(reversed(docs)), seed=7) == queries
    assert corpus_queries(docs, seed=8) != queries
