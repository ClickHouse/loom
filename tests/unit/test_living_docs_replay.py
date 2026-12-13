"""The release replay's offline parts: the decision rule in its order, the marginal top-ups,
the sampler's determinism, the label schema and the replay's fetch units."""

from __future__ import annotations

import csv
from collections import Counter
from pathlib import Path
from typing import Any

from bench.living_docs_label import (
    CHANNELS,
    FLOOR,
    LABEL_FIELDS,
    MARGINALS,
    Rate,
    decide,
    draw,
    fails,
    label_problems,
    score,
    small_marginals,
    write_jsonl,
)
from bench.living_docs_replay import Commit, plan_units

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


def test_the_release_needs_the_overall_figure_at_seventy_percent_whatever_the_count() -> None:
    rows = labels("inline", "body", 3, 3)
    report = decide(rows, small_marginals(rows))
    assert report["overall"]["fails"]
    assert not report["release"]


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
        w = csv.DictWriter(f, fieldnames=["repository", "marks", *CHANNELS])
        w.writeheader()
        for repo, n in [("mono", 0)] * 18 + [("mono", 3), ("mono", 4), ("lib", 0), ("lib", 1)]:
            w.writerow({"repository": repo, "marks": n} | dict.fromkeys(CHANNELS, 0))
    report = score(tmp_path)
    assert report["busy_repositories"] == {"mono": ["formatting"]}
    assert report["marks_per_unit"]["mono"]["marks"]["p95"] == 3.0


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
