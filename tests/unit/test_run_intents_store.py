"""`loom.run_intents` statements on clickhouse-local against the production tables: repeated
reports merge into their key, the overlap read returns only other live runs' rows on the
bound keys, a run's own intents read back in its repository, and a user erasure finds
every row a person reported."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now_ms
from server.erasure.store import steps_ledgers
from server.tasks.store import run_intents as store
from server.tasks.store.rows import RunIntentRow
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.schema_ddl import column_names

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG, NS = "o", "n"
REPO, MEMBER = "aaaaaaaaaa", "bbbbbbbbbb"


def _intent(run_id: str, path: str, symbol: str = "", kind: str = "path", **over: Any) -> Any:
    now = naive_utc_now_ms()
    row: dict[str, Any] = {
        "org": ORG,
        "repo_id": REPO,
        "path": path,
        "symbol": symbol,
        "namespace": NS,
        "run_id": run_id,
        "source": "edited",
        "kind": kind,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "actor": "human:ana@x.io",
        "source_class": "observed",
        "branch": "main",
        "summary": "",
        "subagent": "",
        "first_seen": now,
        "last_seen": now,
        **over,
    }
    return row


def _state(run_id: str, ns: str = NS, **over: Any) -> dict[str, Any]:
    now = naive_utc_now_ms()
    return {
        "org": ORG,
        "namespace": ns,
        "agent": "a",
        "run_id": run_id,
        "actor": "human:bo@x.io",
        "status": "active",
        "last_activity_at": now,
        "started_at": now - timedelta(minutes=5),
        "updated_at": now,
        "version": 1,
        **over,
    }


async def _kept(tmp_path: Path, *states: dict[str, Any]) -> KeptCH:
    # code_run_links: a user erasure's run ledger step deletes its rows too.
    ch = KeptCH(
        tmp_path, ddl("run_intents"), ddl("run_state"), ddl("run_checks"), ddl("code_run_links")
    )
    if states:
        await ch.insert("loom.run_state", list(states))
    return ch


async def _hits(ch: KeptCH, **over: Any) -> tuple[list[dict[str, Any]], bool]:
    args: dict[str, Any] = {
        "repo_id": REPO,
        "files": [(REPO, "src/a.py")],
        "symbols": [],
        "ns": NS,
        "run_id": "mine",
    }
    args |= over
    return await store.overlap_hits(
        ch, ORG, args.pop("repo_id"), args.pop("files"), args.pop("symbols"), **args
    )


@pytest.mark.asyncio
async def test_every_column_is_written(tmp_path: Path) -> None:
    assert list(store.RUN_INTENT_COLUMNS) == column_names("run_intents")
    assert set(RunIntentRow.__annotations__) == set(store.RUN_INTENT_COLUMNS)
    ch = await _kept(tmp_path)
    await store.insert(ch, [])
    await store.insert(ch, [_intent("r1", "src/a.py")])
    assert len(await store.for_run(ch, ORG, REPO, NS, "r1")) == 1


@pytest.mark.asyncio
async def test_repeated_reports_merge_into_their_key(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    # Two days apart: two day partitions, merged by the read's GROUP BY.
    late = naive_utc_now_ms().replace(microsecond=0) - timedelta(hours=1)
    early = late - timedelta(days=2)
    await store.insert(ch, [_intent("r1", "src/a.py", first_seen=late, last_seen=late)])
    await store.insert(ch, [_intent("r1", "src/a.py", first_seen=early, last_seen=early)])
    await store.insert(ch, [_intent("r1", "src/b.py", "pkg.f", "symbol", source="declared")])
    rows = await store.for_run(ch, ORG, REPO, NS, "r1")
    by_path = {r["path"]: r for r in rows}
    assert (by_path["src/a.py"]["seen_first"], by_path["src/a.py"]["seen_last"]) == (early, late)
    assert (by_path["src/b.py"]["symbol"], by_path["src/b.py"]["source"]) == ("pkg.f", "declared")
    # The most recently seen first.
    assert [r["path"] for r in rows] == ["src/b.py", "src/a.py"]
    assert await store.for_run(ch, ORG, MEMBER, NS, "r1") == []


@pytest.mark.asyncio
async def test_a_run_read_with_no_repository_lists_its_rows_in_every_one(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    await store.insert(
        ch,
        [
            _intent("r1", "src/a.py"),
            _intent("r1", "svc/use.py", "pkg.f", "radius", repo_id=MEMBER),
            _intent("r2", "src/a.py"),
            _intent("r1", "src/a.py", namespace="other"),
        ],
    )
    rows = await store.for_run(ch, ORG, "", NS, "r1")
    assert sorted((r["repo_id"], r["path"], r["kind"]) for r in rows) == [
        (REPO, "src/a.py", "path"),
        (MEMBER, "svc/use.py", "radius"),
    ]
    assert await store.for_run(ch, ORG, "", NS, "r3") == []


@pytest.mark.asyncio
async def test_one_key_in_two_repositories_reads_as_two(tmp_path: Path) -> None:
    """A run's callers of one name at one path in two members of its group are two
    intents, each with its own repository and times."""
    ch = await _kept(tmp_path)
    late = naive_utc_now_ms().replace(microsecond=0) - timedelta(minutes=5)
    early = late - timedelta(hours=1)
    seen = {REPO: early, MEMBER: late}
    await store.insert(
        ch,
        [
            _intent("r1", "src/util.py", "pkg.f", "radius", repo_id=r, first_seen=t, last_seen=t)
            for r, t in seen.items()
        ],
    )
    rows = await store.for_run(ch, ORG, "", NS, "r1")
    assert [(r["repo_id"], r["seen_first"], r["seen_last"]) for r in rows] == [
        (MEMBER, late, late),
        (REPO, early, early),
    ]


@pytest.mark.asyncio
async def test_two_principals_reports_of_one_key_read_as_one(tmp_path: Path) -> None:
    """A service run's key reported by two principals stays two rows through a merge,
    and both reads answer it once: the earliest first report, the latest last one, and
    the summary seen last."""
    ch = await _kept(tmp_path, _state("mine"), _state("svc"))
    late = naive_utc_now_ms().replace(microsecond=0) - timedelta(minutes=5)
    early = late - timedelta(minutes=30)
    for actor, summary, at in (
        ("human:ben@x.io", "plan B", late),
        ("process:orch", "plan A", early),
    ):
        await store.insert(
            ch,
            [
                _intent(
                    "svc",
                    "src/a.py",
                    source="declared",
                    actor=actor,
                    summary=summary,
                    first_seen=at,
                    last_seen=at,
                )
            ],
        )
    await ch.execute("OPTIMIZE TABLE loom.run_intents FINAL")
    assert len(await ch.query_all("SELECT actor FROM loom.run_intents")) == 2
    (listed,) = await store.for_run(ch, ORG, REPO, NS, "svc")
    assert (listed["path"], listed["seen_first"], listed["seen_last"]) == ("src/a.py", early, late)
    (hit,), cut = await _hits(ch)
    assert not cut
    assert (hit["run_id"], hit["o_summary"], hit["seen_last"]) == ("svc", "plan B", late)


@pytest.mark.asyncio
async def test_the_overlap_read_returns_other_live_runs_on_the_bound_keys(
    tmp_path: Path,
) -> None:
    silent = naive_utc_now_ms() - timedelta(minutes=61)
    ch = await _kept(
        tmp_path,
        _state("mine"),
        _state("live"),
        _state("closed", status="completed"),
        _state("silent", last_activity_at=silent),
        _state("live", ns="other"),
    )
    await store.insert(
        ch,
        [
            _intent("mine", "src/a.py"),
            _intent("live", "src/a.py", summary="rework a"),
            _intent("live", "src/zzz.py"),
            _intent("closed", "src/a.py"),
            _intent("silent", "src/a.py"),
            _intent("live", "src/a.py", namespace="other"),
            _intent("nostate", "src/a.py"),
            _intent("live", "src/a.py", repo_id=MEMBER),
        ],
    )
    rows, cut = await _hits(ch)
    assert not cut
    got = sorted((r["namespace"], r["run_id"], r["repo_id"], r["path"]) for r in rows)
    assert got == [("n", "live", REPO, "src/a.py"), ("other", "live", REPO, "src/a.py")]
    mine = next(r for r in rows if r["namespace"] == NS)
    assert (mine["o_summary"], mine["kind"]) == ("rework a", "path")
    rows, _ = await _hits(ch, files=[(REPO, "src/a.py"), (MEMBER, "src/a.py")])
    assert sorted((r["namespace"], r["repo_id"]) for r in rows) == [
        ("n", REPO),
        ("n", MEMBER),
        ("other", REPO),
    ]


@pytest.mark.asyncio
async def test_a_members_rows_at_the_runs_own_paths_are_neither_read_nor_counted(
    tmp_path: Path,
) -> None:
    """The file statement binds the call's exact (repo_id, path) pairs: a group member's
    file at a path the run changes in its own repository, and the run's repository's file
    at a member's caller path, never meet the call's rows, and newer and enough to fill
    the limit, they leave the call's own file in place and cut nothing."""
    ch = await _kept(tmp_path, _state("mine"), _state("live"))
    await ch.execute(
        f"""
        INSERT INTO loom.run_state (org, namespace, run_id, actor, status, version,
                                    last_activity_at)
        SELECT 'o', 'n', concat('m-', toString(number)), 'human:x', 'active', 1, now64(3)
        FROM numbers({store.OVERLAP_ROWS})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.run_intents
            (org, repo_id, path, symbol, namespace, run_id, source, kind, actor,
             first_seen, last_seen)
        SELECT 'o', if(number % 2 = 0, '{MEMBER}', '{REPO}'),
               if(number % 2 = 0, 'README.md', 'svc/use.py'), '', 'n',
               concat('m-', toString(number)), 'edited', 'path', 'human:x', now64(3), now64(3)
        FROM numbers({store.OVERLAP_ROWS})
        """
    )
    older = naive_utc_now_ms() - timedelta(minutes=10)
    await store.insert(
        ch,
        [
            _intent("live", "README.md", first_seen=older, last_seen=older),
            _intent("live", "svc/use.py", "pkg.f", "radius", repo_id=MEMBER),
        ],
    )
    rows, cut = await _hits(ch, files=[(REPO, "README.md"), (MEMBER, "svc/use.py")])
    assert not cut
    assert sorted((r["run_id"], r["repo_id"], r["path"]) for r in rows) == [
        ("live", REPO, "README.md"),
        ("live", MEMBER, "svc/use.py"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("later_first", [True, False])
async def test_a_keys_summary_is_the_one_written_last(tmp_path: Path, later_first: bool) -> None:
    """A key declared on two days sits in two partitions, which never merge: the read
    answers the later day's summary whichever was inserted first."""
    ch = await _kept(tmp_path, _state("live"))
    late = naive_utc_now_ms().replace(microsecond=0) - timedelta(hours=1)
    early = late - timedelta(days=1)
    rows = [
        _intent("live", "src/a.py", source="declared", summary=text, first_seen=at, last_seen=at)
        for text, at in (("plan B", late), ("plan A", early))
    ]
    for row in rows if later_first else rows[::-1]:
        await store.insert(ch, [row])
    (row,), _ = await _hits(ch)
    assert (row["o_summary"], row["seen_last"]) == ("plan B", late)


@pytest.mark.asyncio
async def test_unresolved_symbols_are_read_by_name(tmp_path: Path) -> None:
    ch = await _kept(tmp_path, _state("mine"), _state("live"))
    await store.insert(
        ch,
        [
            _intent("live", "", "pkg.f", "symbol"),
            _intent("live", "src/f.py", "pkg.f", "symbol"),
            _intent("live", "", "pkg.g", "symbol"),
        ],
    )
    rows, _ = await _hits(ch, files=[], symbols=["pkg.f"])
    assert [(r["path"], r["symbol"]) for r in rows] == [("", "pkg.f")]
    assert (await _hits(ch, files=[], symbols=[]))[0] == []


@pytest.mark.asyncio
async def test_a_members_unresolved_symbols_are_neither_read_nor_counted(tmp_path: Path) -> None:
    """A run's unresolved symbols are in its own repository and meet only there: a group
    member's rows of the same name, newer and enough to fill the limit, leave the run's
    repository's row in place and cut nothing."""
    ch = await _kept(tmp_path, _state("mine"), _state("live"))
    await ch.execute(
        f"""
        INSERT INTO loom.run_state (org, namespace, run_id, actor, status, version,
                                    last_activity_at)
        SELECT 'o', 'n', concat('m-', toString(number)), 'human:x', 'active', 1, now64(3)
        FROM numbers({store.OVERLAP_ROWS})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.run_intents
            (org, repo_id, path, symbol, namespace, run_id, source, kind, actor,
             first_seen, last_seen)
        SELECT 'o', '{MEMBER}', '', 'pkg.f', 'n', concat('m-', toString(number)), 'edited',
               'symbol', 'human:x', now64(3), now64(3)
        FROM numbers({store.OVERLAP_ROWS})
        """
    )
    older = naive_utc_now_ms() - timedelta(minutes=10)
    await store.insert(
        ch, [_intent("live", "", "pkg.f", "symbol", first_seen=older, last_seen=older)]
    )
    rows, cut = await _hits(ch, files=[], symbols=["pkg.f"])
    assert not cut
    assert [(r["run_id"], r["repo_id"]) for r in rows] == [("live", REPO)]


@pytest.mark.asyncio
async def test_a_dropped_day_leaves_the_later_days_row(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    late = naive_utc_now_ms().replace(microsecond=0) - timedelta(hours=1)
    early = late - timedelta(days=3)
    await store.insert(ch, [_intent("r1", "src/a.py", first_seen=early, last_seen=early)])
    await store.insert(ch, [_intent("r1", "src/a.py", first_seen=late, last_seen=late)])
    await ch.execute(f"ALTER TABLE loom.run_intents DROP PARTITION {early:%Y%m%d}")
    (row,) = await store.for_run(ch, ORG, REPO, NS, "r1")
    assert (row["seen_first"], row["seen_last"]) == (late, late)


@pytest.mark.asyncio
async def test_finished_runs_on_a_busy_file_never_fill_the_read(tmp_path: Path) -> None:
    ch = await _kept(tmp_path, _state("mine"), _state("live"))
    # 200 finished runs, 30 keys each on one file, all seen after the live run's row.
    await ch.execute(
        """
        INSERT INTO loom.run_state (org, namespace, run_id, actor, status, version)
        SELECT 'o', 'n', concat('done-', toString(number)), 'human:x', 'completed', 1
        FROM numbers(200)
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.run_intents
            (org, repo_id, path, symbol, namespace, run_id, source, kind, actor,
             first_seen, last_seen)
        SELECT 'o', '{REPO}', 'src/hot.py', concat('pkg.s', toString(number % 30)), 'n',
               concat('done-', toString(intDiv(number, 30))), 'edited', 'radius', 'human:x',
               now64(3), now64(3)
        FROM numbers(6000)
        """
    )
    older = naive_utc_now_ms() - timedelta(minutes=10)
    await store.insert(ch, [_intent("live", "src/hot.py", first_seen=older, last_seen=older)])
    rows, cut = await _hits(ch, files=[(REPO, "src/hot.py")])
    assert not cut
    assert [(r["run_id"], r["kind"]) for r in rows] == [("live", "path")]


@pytest.mark.asyncio
async def test_a_runs_caller_rows_in_a_group_member_are_read_there(tmp_path: Path) -> None:
    # The run works in REPO; a file of MEMBER calls a symbol it changes.
    ch = await _kept(tmp_path, _state("mine", repo_id=MEMBER), _state("live", repo_id=REPO))
    await store.insert(ch, [_intent("live", "svc/use.py", "pkg.f", "radius", repo_id=MEMBER)])
    rows, _ = await _hits(ch, files=[(MEMBER, "svc/use.py")])
    assert [(r["run_id"], r["repo_id"], r["kind"]) for r in rows] == [("live", MEMBER, "radius")]


@pytest.mark.asyncio
async def test_a_read_past_its_limit_keeps_the_newest_keys_and_says_so(tmp_path: Path) -> None:
    ch = await _kept(tmp_path, _state("mine"), _state("live"))
    await ch.execute(
        f"""
        INSERT INTO loom.run_intents
            (org, repo_id, path, symbol, namespace, run_id, source, kind, actor,
             first_seen, last_seen)
        SELECT 'o', '{REPO}', 'src/hot.py', concat('pkg.s', toString(number)), 'n', 'live',
               'edited', 'radius', 'human:x', now64(3) - toIntervalMillisecond(number),
               now64(3) - toIntervalMillisecond(number)
        FROM numbers({store.OVERLAP_ROWS + 1})
        """
    )
    rows, cut = await _hits(ch, files=[(REPO, "src/hot.py")])
    assert cut
    assert len(rows) == store.OVERLAP_ROWS
    assert f"pkg.s{store.OVERLAP_ROWS}" not in {r["symbol"] for r in rows}
    assert rows[0]["symbol"] == "pkg.s0"


@pytest.mark.asyncio
async def test_a_user_erasure_reaches_a_key_two_principals_reported(tmp_path: Path) -> None:
    """Any writer of the namespace reports a service run's intents. Two principals' reports
    of one key stay two rows through a merge, so the second's user erasure, which finds
    rows by `actor` (the run is filed under no user), leaves none of their summary and
    the first's row whole."""
    ch = await _kept(tmp_path)
    for actor, summary in (("process:orch", "plan"), ("human:ben@x.io", "move ben's export")):
        await store.insert(
            ch,
            [_intent("svc", "src/a.py", source="declared", actor=actor, summary=summary)],
        )
    await ch.execute("OPTIMIZE TABLE loom.run_intents FINAL")
    assert await steps_ledgers.delete_run_ledger_by_user(ORG, "ben", ["ben@x.io"], ch=ch) == 1
    rows = await ch.query_all("SELECT actor, summary FROM loom.run_intents")
    assert rows == [{"actor": "process:orch", "summary": "plan"}]
