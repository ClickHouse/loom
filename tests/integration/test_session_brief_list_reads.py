"""What `session.brief_list` reads, against a live server.

On a namespace of 2,000 briefs saved three times each, the list reads at most a quarter
of the bytes the one statement it replaced read, with a key prefix and without; its first
statement names neither text column; a key prefix is a primary-key range; and a
workstream deleted and saved again from another branch is listed for that branch only.
Read sizes come from `system.query_log`. Needs LOOM_BASE_URL (skips otherwise).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

NS = "coding"
AGENT = "claude-code"
BRIEFS = 2000
VERSIONS = 3
LIMIT = 10
_BRIEF_TABLES = ["loom.session_briefs", "loom.session_brief_revisions", "loom.session_brief_marks"]

# The statement session.brief_list sent before it read in phases: every column of every
# version of every brief, the newest version per brief taken before the filters.
_BASELINE = """
SELECT org, namespace, brief_key, agent, user_id, session_id, source_sessions, project, repo,
       branch, head_sha, revision, trigger, author, goal, sections, rendered, event_cursor,
       events_total, source_chars, brief_chars, dropped_ungrounded, prompt_version, llm_model,
       tokens_in, tokens_out, actor, source_class, created_at, updated_at, tombstoned_at, version
FROM (
    SELECT org, namespace, brief_key, agent, user_id, session_id, source_sessions, project,
           repo, branch, head_sha, revision, trigger, author, goal, sections, rendered,
           event_cursor, events_total, source_chars, brief_chars, dropped_ungrounded,
           prompt_version, llm_model, tokens_in, tokens_out, actor, source_class, created_at,
           updated_at, tombstoned_at, version
    FROM loom.session_briefs
    WHERE org = {org:String} AND namespace = {ns:String}
    ORDER BY brief_key, version DESC
    LIMIT 1 BY brief_key
)
WHERE tombstoned_at IS NULL
ORDER BY updated_at DESC
LIMIT {lim:UInt32}
"""

# One save of every brief: half under `work/`. A brief's recency is unrelated to its key's
# place in the sort order, as in a real namespace, and its sections and rendered text run
# to about 3 KB each, as a revised brief's do.
_SEED = """
INSERT INTO loom.session_briefs
    (org, namespace, brief_key, agent, user_id, session_id, project, repo, branch, revision,
     trigger, author, goal, sections, rendered, brief_chars, actor, created_at, updated_at,
     version)
SELECT {org:String}, {ns:String},
       if(number % 2 = 0, concat('work/w', toString(number)), concat('auto/app/b', toString(number))),
       'claude-code', '-', '-', 'app', 'org/app', concat('feat/b', toString(number % 37)),
       {v:UInt32} + 1, 'manual', 'model', concat('goal of brief ', toString(number)),
       concat('{"goal":"goal of brief ', toString(number), '","status":"',
              repeat(concat('step ', toString(number), ' done; '), 200), '"}'),
       concat('# Session brief\n', repeat(concat('- step ', toString(number), ' done\n'), 200)),
       3000, 'human:dev@loom.test', now64(3) - toIntervalDay(1),
       now64(3) - toIntervalSecond(({briefs:UInt32} - (number * 7919) % {briefs:UInt32}) * 10)
           + toIntervalMillisecond({v:UInt32}),
       1000 + {v:UInt32}
FROM numbers({briefs:UInt32})
"""


@dataclass
class _Desk:
    c: httpx.AsyncClient
    org: str
    tok: str

    async def call(self, op: str, **extra: Any) -> httpx.Response:
        body = {"org": self.org, "namespace": NS, "agent": AGENT, **extra}
        r = await self.c.post(
            f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {self.tok}"}
        )
        assert r.status_code == 200, (op, r.status_code, r.text[:400])
        return r

    async def listed(self, **extra: Any) -> tuple[str, list[dict[str, Any]]]:
        """The list's request id and its briefs."""
        r = await self.call("session.brief_list", **extra)
        return r.headers["X-Request-Id"], list(r.json()["briefs"])


@pytest.fixture
async def desks(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Callable[[], _Desk]]:
    """Each call: a writer's desk on `NS` of a fresh org."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:

        def desk() -> _Desk:
            org = unique_org("brief-list-reads")
            tok = mint_test_token(
                org=org,
                namespaces=[NS],
                roles=["writer"],
                subject="dev@loom.test",
                is_service_account=False,
            )
            return _Desk(c, org, tok)

        yield desk


def _seed(ch_client: Any, org: str, briefs: int, versions: int) -> None:
    """Each version in its own insert, as each save is: rows of one insert that share a key
    are merged into one at insert time."""
    for v in range(versions):
        ch_client.command(_SEED, parameters={"org": org, "ns": NS, "briefs": briefs, "v": v})


def _rows_stored(ch_client: Any, org: str) -> int:
    """The org's stored versions: fewer once a background merge has replaced some."""
    return int(
        ch_client.query(
            "SELECT count() FROM loom.session_briefs WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows[0][0]
    )


def _logged(ch_client: Any, comment: str) -> list[tuple[str, int, list[str]]]:
    """(query, read_bytes, columns) of each finished statement on a brief table whose
    log_comment starts with `comment` (a statement digest may follow it)."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    return [
        (str(q), int(b), list(cols))
        for q, b, cols in ch_client.query(
            "SELECT query, read_bytes, columns FROM system.query_log"
            " WHERE event_date >= yesterday() AND type = 'QueryFinish'"
            " AND startsWith(log_comment, {c:String}) AND hasAny(tables, {t:Array(String)})",
            parameters={"c": comment, "t": _BRIEF_TABLES},
        ).result_rows
    ]


async def _measure(desk: _Desk, ch_client: Any) -> dict[str, int] | None:
    """Bytes read by the list without and with a key prefix, and by the baseline, all on
    one state of the seed; None when a merge replaced some of its versions meanwhile."""
    stored = _rows_stored(ch_client, desk.org)
    whole, _ = await desk.listed(limit=LIMIT)
    work, briefs = await desk.listed(limit=LIMIT, key_prefixes=["work/"])
    assert len(briefs) == LIMIT and all(b["brief_key"].startswith("work/") for b in briefs)
    marker = f"it.brief_list_reads.{uuid.uuid4().hex[:8]}"
    ch_client.query(
        _BASELINE,
        parameters={"org": desk.org, "ns": NS, "lim": LIMIT},
        settings={"log_comment": marker},
    )
    if not stored == _rows_stored(ch_client, desk.org) == BRIEFS * VERSIONS:
        return None
    read: dict[str, int] = {}
    for name, comment in (
        ("baseline", marker),
        ("list", f"session.brief_list {whole}"),
        ("list work/", f"session.brief_list {work}"),
    ):
        logged = _logged(ch_client, comment)
        for query, read_bytes, _ in logged:
            print(f"{name}: {read_bytes:>10,} B  {' '.join(query.split())[:90]}")
        read[name] = sum(b for _, b, _ in logged)
    return read


async def test_list_reads_a_quarter_of_the_old_bytes(desks: Any, ch_client: Any) -> None:
    read = None
    for _ in range(3):  # a fresh seed when a background merge moved the last one
        desk = desks()
        _seed(ch_client, desk.org, BRIEFS, VERSIONS)
        read = await _measure(desk, ch_client)
        if read is not None:
            break
    assert read is not None, "a background merge replaced the seed's versions three times"
    baseline = read["baseline"]
    for name in ("list", "list work/"):
        share = read[name] / baseline
        print(f"{name}: {read[name]:,} of {baseline:,} B ({share:.1%})")
        assert share <= 0.25, (name, read)


async def test_phase_one_reads_no_text_column(desks: Any, ch_client: Any) -> None:
    desk = desks()
    _seed(ch_client, desk.org, 40, 2)
    # Every join the first statement can carry: the branch's revisions and the marks.
    rid, briefs = await desk.listed(
        key_prefixes=["work/", "auto/"], repo="org/app", branch="feat/b2", state="open"
    )
    assert {b["brief_key"] for b in briefs} == {"work/w2", "auto/app/b39"}
    logged = _logged(ch_client, f"session.brief_list {rid}")
    # The log holds a statement as ClickHouse formatted it, without its marker comment.
    [first] = [cols for query, _, cols in logged if "LIMIT 1 BY brief_key" in query]
    assert "loom.session_briefs.brief_key" in first
    assert not [c for c in first if c.endswith((".sections", ".rendered"))], first


def test_the_prefix_is_a_primary_key_range(ch_client: Any) -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import session_briefs as repo

    params: dict[str, Any] = {"org": unique_org("brief-list-plan"), "ns": NS, "lim": LIMIT}
    sql = repo._listing_sql(repo.ListFilters(key_prefixes=("work/",)), WHOLE_NAMESPACE, params)
    explained = ch_client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params)
    plan = [str(row[0]) for row in explained.result_rows]
    at = next(i for i, line in enumerate(plan) if "PrimaryKey" in line)
    condition = next(line for line in plan[at:] if "Condition:" in line)
    assert "brief_key in ['work/', 'work0')" in condition, plan


async def test_a_workstream_recreated_is_not_listed_for_a_branch_only_its_earlier_life_saved_from(
    desks: Any, ch_client: Any
) -> None:
    desk, key = desks(), f"work/x-{uuid.uuid4().hex[:6]}"

    async def save(branch: str) -> None:
        r = await desk.call(
            "session.brief_save",
            brief_key=key,
            repo="org/app",
            branch=branch,
            trigger="manual",
            sections={"goal": f"on {branch}"},
        )
        assert r.json()["changed"], r.json()

    await save("feat/a")
    deleted = await desk.call("session.brief_delete", brief_key=key)
    assert deleted.json()["deleted"]
    await save("main")

    _, on_a = await desk.listed(branch="feat/a")
    assert on_a == []
    _, on_main = await desk.listed(branch="main", repo="org/app")
    [item] = on_main
    created = ch_client.query(
        "SELECT created_at FROM loom.session_briefs FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND brief_key = {key:String}",
        parameters={"org": desk.org, "ns": NS, "key": key},
    ).result_rows[0][0]
    assert (item["brief_key"], item["goal"], item["branches"]) == (key, "on main", ["main"])
    saved_at = datetime.fromisoformat(item["branch_saved_at"])
    assert saved_at == datetime.fromisoformat(item["updated_at"])
    assert saved_at >= created.replace(tzinfo=None)
