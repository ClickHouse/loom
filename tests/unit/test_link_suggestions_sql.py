"""The suggestion store's statements, run as real SQL on clickhouse-local over the
migration's tables: the due read takes owed jobs and lapsed leases of its window, FINAL
serves a suggestion's newest version, the page cursor walks every pending suggestion
once, a revision's read needs both its row and its hash, and the TTL removes a
suggestion in every state while its rejection stays."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.label_scope import LabelScope
from server.memory.domain import link_suggestions as domain
from server.memory.store import link_suggestions as store
from server.memory.store import reads
from server.memory.store.rows import MemoryRow, build_memory_version_row
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_link_suggestions_store import job_row, suggestion

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# By the clock: an insert drops a row already past its TTL.
NOW = naive_utc_now().replace(microsecond=0)
TABLES = ("memory_suggestion_jobs", "memory_suggestions", "memory_suggestion_rejections")


@pytest.fixture
def local(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, *(ddl(t) for t in TABLES))


def _link(n: int, **over: Any) -> dict[str, Any]:
    """The pending link suggestion `n`, from `k{n}` to `t{n}`, made at NOW."""
    fp = domain.fingerprint_link("o", "team", f"k{n}", "depends_on", f"t{n}")
    ends = {"memory_key": f"k{n}", "from_key": f"k{n}", "to_key": f"t{n}", "target_key": f"t{n}"}
    return suggestion(fingerprint=fp, **({"suggested_at": NOW} | ends | over))


def _kind(key: str, kind: str, **over: Any) -> dict[str, Any]:
    fp = domain.fingerprint_kind("o", "team", key, kind)
    ends = {"memory_key": key, "from_key": key, "to_key": "", "target_key": ""}
    made = {"suggested_at": NOW, "type": "kind", "relation": "", "suggested_kind": kind}
    return suggestion(fingerprint=fp, **(made | ends | over))


def _job(capture_id: str, **over: Any) -> dict[str, Any]:
    return job_row(**({"capture_id": capture_id, "enqueued_at": NOW, "updated_at": NOW} | over))


async def test_due_jobs_takes_owed_and_lapsed_leases(local: KeptCH) -> None:
    jobs = [
        _job("owed", enqueued_at=NOW - timedelta(hours=2)),
        _job("lapsed", state="running", lease_until=NOW - timedelta(minutes=1)),
        _job("leased", state="running", lease_until=NOW + timedelta(minutes=5)),
        _job("done", state="done"),
        _job("old", enqueued_at=NOW - timedelta(days=2)),
        _job(
            "old_leased",
            state="running",
            enqueued_at=NOW - timedelta(days=2),
            lease_until=NOW + timedelta(minutes=2),
        ),
        _job("refused", org="held"),
    ]
    await store.put_jobs(jobs, ch=local)
    due = await store.due_jobs(limit=10, exclude_orgs=["held"], now=NOW, ch=local)
    assert [r["capture_id"] for r in due] == ["owed", "lapsed"]
    job = store.Job.from_row(due[0])
    assert job.memory_ids == ("m-1", "m-2") and job.enqueued_at == NOW - timedelta(hours=2)
    # Past the due read's window, the stale sweep finds what is still owed or running,
    # whatever its lease: it ends jobs and claims none.
    stale = await store.stale_jobs(now=NOW, ch=local)
    assert [r["capture_id"] for r in stale] == ["old", "old_leased"]
    # A claim reads the job's newest version.
    await store.put_jobs([store.job_version(job, now=NOW, state="running")], ch=local)
    claimed = await store.job("o", "team", "owed", ch=local)
    assert claimed is not None and claimed["state"] == "running"
    # The sweep's re-read answers each job's newest version, and nothing for a job gone.
    keys = [("o", "team", "owed"), ("o", "team", "old"), ("o", "team", "erased")]
    assert await store.newest_versions(keys, ch=local) == {
        keys[0]: claimed["version"],
        keys[1]: stale[0]["version"],
    }


async def test_final_keeps_the_newest_version(local: KeptCH) -> None:
    pending = _link(1)
    await store.put_suggestions([pending], ch=local)
    later = NOW + timedelta(hours=1)
    rejected = store.suggestion_version(
        pending, state="rejected", now=later, decided_by="human:ana", decided_at=later
    )
    await store.put_suggestions([rejected], ch=local)
    fp = pending["fingerprint"]
    [row] = (await store.by_fingerprints("o", "team", [fp], ch=local)).values()
    assert (row["state"], row["reason"], row["decided_by"]) == ("rejected", "", "human:ana")
    [by_id] = await store.by_ids("o", "team", [domain.wire_id(fp)], ch=local)
    assert hash_text(by_id["fingerprint"]) == fp and by_id["state"] == "rejected"
    assert await store.pending_page("o", "team", now=NOW, ch=local) == []
    assert await store.pending_for_rows("o", "team", ["m-1"], ch=local) == []


async def test_pending_page_cursor_order(local: KeptCH) -> None:
    """Two suggestions share a `suggested_at`: the fingerprint orders them, so a page that
    ends between them neither repeats nor skips one."""
    at = [NOW, NOW, NOW - timedelta(minutes=1), NOW - timedelta(minutes=2), NOW]
    rows = [_link(n, suggested_at=t) for n, t in enumerate(at)]
    expired = _link(9, expires_at=NOW - timedelta(seconds=1))
    await store.put_suggestions([*rows, expired], ch=local)
    walked: list[str] = []
    after = None
    while page := await store.pending_page("o", "team", now=NOW, after=after, scan=2, ch=local):
        walked += [hash_text(r["fingerprint"]) for r in page]
        after = (page[-1]["suggested_at"], hash_text(page[-1]["fingerprint"]))
    newest_first = sorted(rows, key=lambda r: (r["suggested_at"], r["fingerprint"]), reverse=True)
    assert walked == [r["fingerprint"] for r in newest_first]
    # Either end names a key.
    named = await store.pending_for_keys("o", "team", ["t2"], now=NOW, ch=local)
    assert [r["from_key"] for r in named] == ["k2"]


async def test_the_walk_reads_no_text_and_a_reader_only_its_users_suggestions(
    local: KeptCH,
) -> None:
    """Fails when the walk's read returns a suggestion's text, or a read for a user a token
    is narrowed to keeps a suggestion whose end, or a link's target, is another user's row:
    the read's bound would count it."""
    rows = [
        _link(1, user_id="ana", target_user_id="ana"),
        _link(2, user_id="ana", target_user_id="bo"),
        _link(3, user_id="bo", target_user_id="ana"),
        _kind("k4", "hypothesis", user_id="ana", target_user_id="-"),
        _kind("k5", "hypothesis", user_id="bo", target_user_id="-"),
    ]
    await store.put_suggestions(rows, ch=local)
    every = await store.pending_page("o", "team", now=NOW, ch=local)
    assert len(every) == 5
    assert all(set(r) == set(store.WALKED_COLS) for r in every)
    anas = await store.pending_page("o", "team", now=NOW, reader="ana", ch=local)
    assert sorted(hash_text(r["fingerprint"]) for r in anas) == sorted(
        rows[n]["fingerprint"] for n in (0, 3)
    )


async def test_pending_naming_needs_row_and_hash(local: KeptCH) -> None:
    rev, other = "c" * 64, "d" * 64
    mine = {"memory_key": "k", "from_key": "k", "memory_id": "m-k"}
    await store.put_suggestions(
        [
            _link(1, memory_sha256=rev, **mine),
            _link(2, target_key="k", to_key="k", target_memory_id="m-k", target_sha256=rev),
            _link(3, memory_sha256=other, **mine),
            # Another identity's row at `k` with the same text, so the same hash.
            _link(4, memory_key="k", from_key="k", memory_id="m-theirs", memory_sha256=rev),
            _link(5, target_key="k", to_key="k", target_memory_id="m-theirs", target_sha256=rev),
        ],
        ch=local,
    )
    named = await store.pending_naming("o", "team", "k", "m-k", rev, ch=local)
    assert sorted(r["id"] for r in named) == sorted(
        domain.wire_id(_link(n)["fingerprint"]) for n in (1, 2)
    )


async def test_pending_kind_rows_skips_held(local: KeptCH) -> None:
    await store.put_suggestions(
        [
            _kind("a", "requirement", suggested_at=NOW - timedelta(minutes=3)),
            _kind("a", "decision", suggested_status="accepted"),
            _kind("b", "hypothesis", held=1),
            _kind("c", "experiment", suggested_at=NOW - timedelta(minutes=1)),
            _kind("d", "decision"),
            _link(1),
        ],
        ch=local,
    )
    rows = await store.pending_kind_rows("o", "team", exclude_keys=["d"], now=NOW, ch=local)
    assert rows == [("a", "decision", "accepted"), ("c", "experiment", "")]


async def test_rejected_answers_only_rejected_fingerprints(local: KeptCH) -> None:
    gone, kept = _link(1), _link(2)
    await store.put_rejections([store.rejection_row(gone, now=NOW)], ch=local)
    fps = [gone["fingerprint"], kept["fingerprint"]]
    assert await store.rejected("o", "team", fps, ch=local) == {gone["fingerprint"]}
    assert await store.rejected("o", "other", fps, ch=local) == set()


async def test_ttl_removes_every_state_and_keeps_rejections(local: KeptCH) -> None:
    """A version past its `retain_until` goes, whatever its state, at its insert or by the
    next merge; the rejection, which has no TTL, stays."""
    old = datetime(2025, 1, 1)
    gone = old + timedelta(days=1)
    rows = [
        _link(1, first_seen_at=old, retain_until=gone),
        _link(2, first_seen_at=old, state="accepted", reason="", quote="", retain_until=gone),
        _link(3, first_seen_at=old, state="rejected", reason="", quote="", retain_until=gone),
    ]
    await store.put_suggestions(rows, ch=local)
    await store.put_rejections([store.rejection_row(rows[2], now=old)], ch=local)
    for table in ("memory_suggestions", "memory_suggestion_rejections"):
        await local.execute(f"OPTIMIZE TABLE loom.{table} FINAL")
    left = await local.query_all("SELECT count() AS n FROM loom.memory_suggestions")
    assert left == [{"n": 0}]
    [kept] = await local.query_all("SELECT fingerprint FROM loom.memory_suggestion_rejections")
    assert kept["fingerprint"] == rows[2]["fingerprint"]


def _memory(mid: str, key: str, version: int, **over: Any) -> dict[str, Any]:
    """A version of the row `mid` of `key`, as the store inserts it."""
    fields: dict[str, Any] = {
        "memory_id": mid,
        "org": "o",
        "namespace": "team",
        "agent": "a",
        "user_id": "ana",
        "session_id": "s-1",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"the text of {key} at {version}",
        "confidence": 1.0,
        "version": version,
        "pinned": False,
        "created_at": NOW,
        "expires_at": None,
        "content_sha256": f"{version:064d}",
        "actor": "human:ana",
    }
    return build_memory_version_row(MemoryRow(**(fields | over)))


M = [f"00000000-0000-4000-8000-00000000000{n}" for n in range(8)]


async def test_the_end_heads_read_answers_as_the_full_read_of_the_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one statement that judges a suggestion's ends without their text
    answers other heads than the full read by id does: a key's older version, a key whose
    head now carries another id, a deleted head, a row of the derived shadow, or the state,
    hash, writer, identity or successor of a head."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await kept.insert(
        "loom.memory",
        [
            _memory(M[1], "auth/login", 1),
            _memory(M[1], "auth/login", 2, status="proposed", actor="human:bo"),
            # The key's head now carries another id.
            _memory(M[2], "auth/tokens", 1),
            _memory(M[7], "auth/tokens", 2),
            # Deleted.
            _memory(M[3], "auth/gone", 1),
            _memory(M[3], "auth/gone", 2, tombstoned_at=NOW),
            _memory(M[4], "dec:old", 1, status="superseded", superseded_by=M[1]),
            _memory(M[5], "auth/shadow", 1, namespace="team~derived"),
            _memory(M[6], "auth/bo", 1, user_id="bo", session_id="s-2"),
        ],
    )

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(targets))

    monkeypatch.setattr(label_scope, "scope", scope)
    asked = [M[n] for n in range(1, 7)]
    thin = await reads.own_end_heads("o", "team", asked, ch=kept)
    full = await reads.own_heads_by_ids("o", "team", asked, ch=kept)
    assert sorted(thin) == sorted(full) == [M[1], M[4], M[6]]
    fields = ("namespace", "version", "status", "actor", "content_sha256", "superseded_by")
    for mid, head in thin.items():
        row = full[mid]
        assert [getattr(head, f) for f in fields] == [getattr(row, f) for f in fields]
        assert (head.memory_id, head.user_id, head.session_id) == (
            str(row.memory_id),
            row.user_id,
            row.session_id,
        )
    assert (thin[M[1]].status, thin[M[1]].actor) == ("proposed", "human:bo")
    assert thin[M[4]].superseded_by == M[1]
