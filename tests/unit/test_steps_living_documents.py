"""Erasure of parse records, anchors and marks: a user's rows go by whole key, with the
episodes of the open marks that go, a namespace's with it, a completed erasure's
re-verification counts every table and deletes only what was written before its census,
the user's names go blank where the anchor rules and a repository's documents options
record them, and the anchor worker's cursors stop naming an erased document."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.store import steps_living_documents as living_steps
from tests.unit.ch_fake import RecordingCH

ANCHOR_KEY = ("acme-billing", "src/billing.py", "charge", "docs", "doc://b.md", "a1")
OPEN_KEY = ("docs", "doc://c.md", "s1", "code")
EPISODE = "6f1c3a4e-1b2c-4d5e-8f90-123456789abc"
OWN_EPISODE = "0b1c3a4e-1b2c-4d5e-8f90-123456789abc"
# the predicate of the repositories' options that name the user as a setter
_SETTER = "JSONExtractString(detail, 'auto_anchors_set_by')"


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    ran: list[tuple[str, str, dict[str, Any]]] = []

    async def delete(table: str, *, where: str, params: dict[str, Any], ch: Any) -> None:
        ran.append((table, where, params))

    monkeypatch.setattr(living_steps, "run_lightweight_delete", delete)
    return ran


def _row(table: str, key: tuple[str, ...]) -> dict[str, str]:
    return dict(zip(living_steps.SORT_KEYS[table], key, strict=True))


def _user_ch(
    *,
    parses: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    anchors: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    open_marks: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    episodes: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    of_open: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    n: int = 1,
    cursors: list[dict[str, Any]] | None = None,
    rules: int = 0,
    setters: int = 0,
) -> RecordingCH:
    """A store whose user reads answer these keys, whose counts answer `n`, and whose
    `rules` rows and `setters` repositories' documents options naming the user stop
    naming them once rewritten."""
    return (
        RecordingCH()
        .on("FROM loom.document_rules FINAL", [{"n": rules}], times=1)
        .on("FROM loom.document_rules FINAL", [{"n": 0}])
        .on(_SETTER, [{"n": setters}], times=1)
        .on(_SETTER, [{"n": 0}])
        .on("SELECT count() AS n", [{"n": n}])
        .on("FROM loom.code_index_state", cursors or [])
        .on("FROM loom.document_parses WHERE", [_row(living_steps.PARSES, k) for k in parses])
        .on("FROM loom.document_anchors WHERE", [_row(living_steps.ANCHORS, k) for k in anchors])
        .on(
            "SELECT DISTINCT namespace, source_uri, cause, mark_id FROM loom.document_open_marks",
            [_row(living_steps.MARKS, k) for k in of_open],
        )
        .on(
            "FROM loom.document_open_marks WHERE",
            [_row(living_steps.OPEN_MARKS, k) for k in open_marks],
        )
        .on("FROM loom.document_marks WHERE", [_row(living_steps.MARKS, k) for k in episodes])
    )


async def test_a_users_rows_go_by_whole_key(deletes: list[Any]) -> None:
    """Every version of a key goes, whoever wrote it: deleting only the user's versions
    would let FINAL serve an older one again. The episodes of an open mark that goes go
    with it, as do the user's own episodes and mark events."""
    ch = _user_ch(
        parses=[("docs", "doc://a.md")],
        anchors=[ANCHOR_KEY],
        open_marks=[OPEN_KEY],
        of_open=[("docs", "doc://c.md", "code", EPISODE)],
        episodes=[("docs", "doc://d.md", "source", OWN_EPISODE)],
        n=2,
    )
    n, touched = await living_steps.delete_by_user("acme", ["ada", "ada@example.com"], ch=ch)
    assert n == 2 * 5
    assert touched == {
        ("docs", "doc://a.md"),
        ("docs", "doc://b.md"),
        ("docs", "doc://c.md"),
        ("docs", "doc://d.md"),
    }
    (parses_read,) = ch.statements("SELECT DISTINCT namespace, source_uri FROM")
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in parses_read.sql
    assert parses_read.params == {"org": "acme", "uids": ["ada", "ada@example.com"]}
    assert [(t, p.get("keys")) for t, _, p in deletes] == [
        ("loom.document_parses", [("docs", "doc://a.md")]),
        ("loom.document_anchors", [ANCHOR_KEY]),
        ("loom.document_open_marks", [OPEN_KEY]),
        (
            "loom.document_marks",
            [
                ("docs", "doc://c.md", "code", EPISODE),
                ("docs", "doc://d.md", "source", OWN_EPISODE),
            ],
        ),
        ("loom.document_mark_events", None),
    ]
    keyed, (_, events_where, _) = deletes[:-1], deletes[-1]
    for _, where, _ in keyed:
        assert "user_id" not in where
    # an event is a row of its own: the user's go, by the user's spellings
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in events_where


async def test_a_users_names_are_blanked_in_the_rules_rows_that_hold_them(
    deletes: list[Any],
) -> None:
    """A namespace's rules row outlives its setter: the user's identity tuple and the
    setter names that are theirs go blank, and the rest of the row stays."""
    ch = _user_ch(rules=1)
    await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    (rewrite,) = ch.statements("INSERT INTO loom.document_rules", kind="execute")
    assert "if(auto_anchors_set_by IN {actors:Array(String)}, ''" in rewrite.sql
    assert "if(lowerUTF8(user_id) IN {uids:Array(String)}, '-', user_id)" in rewrite.sql
    assert rewrite.params == {
        "org": "acme",
        "uids": ["ada"],
        "actors": ["human:ada", "human:user:ada", "process:ada"],
    }


async def test_a_users_name_is_blanked_where_a_repository_records_them_as_a_setter(
    deletes: list[Any],
) -> None:
    """A repository's documents options outlive the setter of their switches: the
    setter's name and client are merged blank into them, the rest kept, at a version
    past the stored one."""
    ch = _user_ch(setters=1)
    await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    (rewrite,) = ch.statements("INSERT INTO loom.code_index_state", kind="execute")
    assert "jsonMergePatch(detail, {unset:String}) AS detail" in rewrite.sql
    assert "greatest(version + 1, " in rewrite.sql
    assert rewrite.params["actors"] == ["human:ada", "human:user:ada", "process:ada"]
    unset = json.loads(rewrite.params["unset"])
    assert unset == {"auto_anchors_set_by": "", "auto_anchors_channel": ""}


async def test_a_setter_rewrite_that_did_not_land_fails_the_step() -> None:
    """Options that still name the user once rewritten (a set_documents call that read
    them before the rewrite and wrote them after it, or a replica behind the newest
    version) fail the step, so the saga runs it again."""
    ch = RecordingCH().on(_SETTER, [{"n": 1}])
    with pytest.raises(RuntimeError, match="1 of 1 rows still match"):
        await living_steps.scrub_repository_setters("acme", ["ada"], ch=ch)


async def test_a_repair_deletes_only_what_was_written_before_the_census(
    deletes: list[Any],
) -> None:
    """A re-verified user erasure (`before`): each table's keys are those the user wrote
    before the census, every delete keeps what anyone wrote since, and the user's names
    are blanked only in the rules rows and repository options written before it."""
    cut = datetime(2026, 1, 5, 12, 0)
    ch = _user_ch(
        parses=[("docs", "doc://a.md")],
        anchors=[ANCHOR_KEY],
        open_marks=[OPEN_KEY],
        of_open=[("docs", "doc://c.md", "code", EPISODE)],
        episodes=[("docs", "doc://d.md", "source", OWN_EPISODE)],
        rules=1,
    )
    await living_steps.delete_by_user("acme", ["ada"], before=cut, ch=ch)
    version_cut = "version < toUnixTimestamp64Nano({cut:DateTime64(3)})"
    for read in ch.statements("SELECT DISTINCT"):
        bound = "at < {cut" if "document_mark_events" in read.sql else version_cut
        assert bound in read.sql and read.params["cut"] == cut
    assert [t for t, _, _ in deletes] == list(living_steps.LIVING_TABLES)
    for table, where, params in deletes:
        bound = "at < {cut" if table == living_steps.MARK_EVENTS else version_cut
        assert bound in where and params["cut"] == cut
    (rewrite,) = ch.statements("INSERT INTO loom.document_rules", kind="execute")
    (setters,) = ch.statements(_SETTER)
    for scrub in (rewrite, setters):
        assert version_cut in scrub.sql and scrub.params["cut"] == cut


async def test_a_users_keys_are_cut_to_what_one_form_field_carries(deletes: list[Any]) -> None:
    """ClickHouse refuses a bound parameter past `http_max_field_value_size`: the keys
    are cut by their rendered width, not by count."""
    path = "src/" + "billing/" * 20 + "charge.py"
    keys = [(*ANCHOR_KEY[:1], path, *ANCHOR_KEY[2:-1], f"a{i:023x}") for i in range(1_000)]
    ch = _user_ch(anchors=keys, n=1)
    n, touched = await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    anchor_deletes = [p["keys"] for t, _, p in deletes if t == "loom.document_anchors"]
    assert len(anchor_deletes) > 1 and [k for part in anchor_deletes for k in part] == keys
    assert all(ch_params.fits(part) for part in anchor_deletes)
    assert touched == {("docs", "doc://b.md")}
    assert n == len(anchor_deletes) + 1  # one a statement, and the user's events


async def test_a_key_no_row_holds_any_more_runs_no_delete(deletes: list[Any]) -> None:
    ch = _user_ch(parses=[("docs", "doc://a.md")], n=0)
    assert await living_steps.delete_by_user("acme", ["ada"], ch=ch) == (
        0,
        {("docs", "doc://a.md")},
    )
    assert deletes == []


async def test_count_before_reads_every_table_in_the_erasures_scope() -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 4}])
    cut = datetime(2026, 1, 5, tzinfo=UTC)
    tables = len(living_steps.LIVING_TABLES)
    assert (
        await living_steps.count_before(
            "acme", "user", "ada", spellings=["ada"], verified_at=cut, ch=ch
        )
        == 4 * tables
    )
    assert (
        await living_steps.count_before(
            "acme", "namespace", ["docs", "notes"], spellings=[], verified_at=cut, ch=ch
        )
        == 4 * tables
    )
    read = [s.sql.split("FROM ")[1].split()[0] for s in ch.statements("SELECT count()")]
    assert read == list(living_steps.LIVING_TABLES) * 2
    counts = ch.statements("SELECT count()")
    user, ns = counts[0], counts[tables]
    assert user.params == {"uids": ["ada"], "org": "acme", "cut": cut}
    assert ns.params == {"ns": ["docs", "notes"], "org": "acme", "cut": cut}
    # an event has no version: its time bounds it
    events = [s.sql for s in counts if "loom.document_mark_events" in s.sql]
    assert all("at < {cut:DateTime64(3)}" in sql for sql in events)


def _cursor(key: str, value: dict[str, Any], version: int = 3) -> dict[str, Any]:
    return {"state_key": key, "state_value": json.dumps(value), "version": version}


async def test_the_anchor_cursors_that_name_an_erased_document_stop_naming_it() -> None:
    """A cursor's current version is rewritten without the document and every older
    version deleted; a focus item left empty and a tombstone purge cursor that names it
    go whole; a cursor that names another document is left."""
    erased = ("docs", "doc://gone.md")
    ch = RecordingCH().on(
        "FROM loom.code_index_state",
        [
            _cursor("reconcile/acme", {"after": list(erased), "reparsed_in_cycle": 2}),
            _cursor("seen/acme/acme-billing", {"after": ["src/a.py", "f", *erased, "k"]}),
            _cursor("retry/acme/acme-billing", {"docs": [list(erased), ["docs", "doc://b.md"]]}),
            _cursor("focus/acme/d/1", {"docs": [list(erased)], "since": "x"}),
            _cursor("purge/loom.document_parses/acme", {"after": list(erased)}),
            _cursor("purge/loom.document_open_marks/acme", {"after": [*erased, "s1", "code"]}),
            _cursor(
                "purge/loom.document_anchors/acme", {"after": ["c", "p", "q", "docs", "b", "k"]}
            ),
        ],
    )
    await living_steps.scrub_anchor_cursors("acme", set(), {erased}, ch=ch)
    (read,) = ch.statements("FROM loom.code_index_state", kind="query_all")
    assert read.params["purge"] == [
        "purge/loom.document_parses/acme",
        "purge/loom.document_anchors/acme",
        "purge/loom.document_open_marks/acme",
    ]
    written = {
        r["state_key"]: json.loads(r["state_value"]) for r in ch.inserted("loom.code_index_state")
    }
    assert written == {
        "reconcile/acme": {"after": ["docs", ""], "reparsed_in_cycle": 2},
        "seen/acme/acme-billing": {"after": ["src/a.py", "f", "docs", "", ""]},
        "retry/acme/acme-billing": {"docs": [["docs", "doc://b.md"]]},
    }
    dropped = sorted(s.params["key"] for s in ch.statements("DELETE FROM loom.code_index_state"))
    assert dropped == sorted(
        [
            "reconcile/acme",
            "seen/acme/acme-billing",
            "retry/acme/acme-billing",
            "focus/acme/d/1",
            "purge/loom.document_parses/acme",
            "purge/loom.document_open_marks/acme",
        ]
    )
    assert all(s.params["v"] == 4 for s in ch.statements("DELETE FROM loom.code_index_state"))
