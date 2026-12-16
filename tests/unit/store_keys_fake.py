"""The statements over the store keys, in memory, with the compare-and-set a Keeper key has.

`StoreKeysFake` is what `CodeRepo.store_keys`, `store_key`, `create_store_key`,
`cas_store_key`, `report_store_reads` and `store_reads` are against ClickHouse: a key is
created once, and a write lands only while the key is at the revision it was read at. A test
that needs another writer to win a race sets `interfere`: it runs once, as the first write
reaches the key, and its own write lands before the one that was sent (the sent one is then
lost, as Keeper loses it).

`seed` takes rows in the shape the contract hands them out (a repository row and its member
rows) and makes the key they describe, so a test states a registry as it always has.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.code.app.index.store_control.keeper import state
from server.code.domain.index import stores
from server.code.store.index import CodeRepo
from server.code.store.index.store_control import StoreKey

_ENTRY = (
    "store",
    "repository",
    "repo_key",
    "git_remote",
    "trunk_namespace",
    "id_seed",
    "profile_digest",
    "rho_admit",
    "rho_evict",
    "external",
    "pinned",
    "active",
)


def _iso(v: Any) -> str:
    return v.isoformat() if isinstance(v, datetime) else str(v or state.now())


class StoreKeysFake:
    """In-memory store keys of `loom.control_state` and `loom.code_store_reads`."""

    current: StoreKeysFake | None = None  # the one `install` last put in place

    def __init__(self) -> None:
        self.keys: dict[str, StoreKey] = {}
        self.reads: dict[str, dict[str, int]] = {}
        self.writes: list[tuple[str, int, dict[str, Any]]] = []
        self.lost = 0
        self.seeded: set[str] = set()
        self.interfere: Callable[[StoreKeysFake, str], Awaitable[None]] | None = None

    # -- the statements

    async def store_keys(self) -> list[StoreKey]:
        return [self.keys[k] for k in sorted(self.keys)]

    async def store_key(self, key: str) -> StoreKey | None:
        return self.keys.get(key)

    async def create_store_key(self, key: str, body: dict[str, Any]) -> int | bool:
        if key in self.keys:
            return False
        self.keys[key] = StoreKey(key, 1, f"g{len(self.keys) + 1}", "w", _copy(body))
        self.writes.append((key, 1, _copy(body)))
        return 1

    async def cas_store_key(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        if self.interfere is not None:
            run, self.interfere = self.interfere, None
            await run(self, key)
        cur = self.keys.get(key)
        if cur is None or cur.rev != rev or cur.gen != gen:
            self.lost += 1
            return False
        self.keys[key] = StoreKey(key, rev + 1, cur.gen, "w", _copy(body))
        self.writes.append((key, rev + 1, _copy(body)))
        return True

    async def report_store_reads(self, instance_id: str, reads: dict[str, int]) -> None:
        self.reads[instance_id] = dict(reads)

    async def store_reads(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self.reads.items()}

    async def earlier_registry_rows(self) -> list[dict[str, Any]]:
        return []

    # -- what a test sees and sets up

    def rows(self) -> list[dict[str, Any]]:
        return [r for k in sorted(self.keys) for r in state.flatten(self.keys[k])]

    def by_namespace(self) -> dict[str, dict[str, Any]]:
        return {str(r["namespace"]): r for r in self.rows()}

    def seed(self, rows: list[dict[str, Any]]) -> None:
        """The keys the contract-shaped `rows` describe: one per repository row, its members
        the member rows that name its store."""
        self.seeded |= {str(r["namespace"]) for r in rows}
        for head in (r for r in rows if r.get("row_kind") == stores.REPOSITORY_ROW):
            org, name = str(head["org"]), str(head["namespace"])
            entry = {c: head[c] for c in _ENTRY if c in head}
            repository = {
                **entry,
                "namespace": name,
                "retiring": bool(head.get("retiring")),
                "updated_at": _iso(head.get("updated_at")),
            }
            repository.setdefault("store", name)
            members: dict[str, dict[str, Any]] = {}
            for m in rows:
                if (
                    m.get("row_kind") == stores.MEMBER_ROW
                    and str(m["org"]) == org
                    and str(m.get("repository") or "") == name
                ):
                    members[str(m["namespace"])] = {
                        **{c: m[c] for c in _ENTRY if c in m},
                        "repository": name,
                        "toggle": m.get("toggle"),
                        "joining": bool(m.get("joining")),
                        "updated_at": _iso(m.get("updated_at")),
                    }
            identity = str(head.get("repo_key") or "") or f"test:{name}"
            key = state.key_for(org, identity)
            self.keys[key] = StoreKey(
                key,
                int(head.get("version") or 1),
                "seed",
                "seed",
                _body(org, repository, members),
            )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> StoreKeysFake:
        """Run `CodeRepo`'s key statements against this fake."""
        fake = self
        StoreKeysFake.current = self

        def bind(name: str) -> Callable[..., Any]:
            target = getattr(fake, name)

            async def call(_repo: Any, *args: Any, **kwargs: Any) -> Any:
                return await target(*args, **kwargs)

            return call

        for name in (
            "store_keys",
            "store_key",
            "create_store_key",
            "cas_store_key",
            "report_store_reads",
            "store_reads",
            "earlier_registry_rows",
        ):
            monkeypatch.setattr(CodeRepo, name, bind(name))
        return fake


def _copy(body: dict[str, Any]) -> dict[str, Any]:
    import json

    out: dict[str, Any] = json.loads(json.dumps(body, sort_keys=True))
    return out


def _body(
    org: str, repository: dict[str, Any], members: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    return _copy(state.new_body(org, repository, members))


class ControlStateSql:
    """`loom.control_state` as ClickHouse answers its statements (`server.core.control_state`),
    for a test whose client double speaks SQL: a create of a present key raises "Node exists",
    an update whose revision test fails changes nothing, as Keeper's strict mode does."""

    def __init__(self) -> None:
        self.keys: dict[str, tuple[int, str, str, str]] = {}
        self.statements: list[str] = []
        self.reads: dict[str, str] = {}

    @property
    def store_keys(self) -> dict[str, tuple[int, str, str, str]]:
        """The keys of stores (a process's reads documents are not)."""
        return {k: v for k, v in self.keys.items() if k.startswith("code_store/")}

    def row(self, key: str) -> dict[str, Any]:
        rev, by, gen, body = self.keys[key]
        return {"key": key, "rev": rev, "by": by, "gen": gen, "body": body}

    def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        return self.row(params["key"]) if params["key"] in self.keys else None

    def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [self.row(k) for k in sorted(self.keys) if k.startswith(params["prefix"])]

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        key = params["key"]
        if key.startswith("code_store/"):
            self.statements.append(sql.split(" ", 2)[0])
        if sql.startswith("INSERT"):
            if key in self.keys:
                raise RuntimeError("Transaction failed (Node exists)")
            self.keys[key] = (1, params["by"], params["gen"], params["body"])
        elif sql.startswith("ALTER TABLE") and " UPDATE " in sql:
            cur = self.keys.get(key)
            if cur is None or cur[0] != params["rev"]:
                return
            if "old_gen" in sql:
                if cur[2] == params.get("old_gen"):
                    self.keys[key] = (
                        cur[0] + 1,
                        params["by"],
                        params["gen"],
                        params["body"],
                    )
            elif cur[2] == params.get("gen") and params.get("tombstone") != cur[3]:
                # UPDATE carries a new nonce; TOMBSTONE_UPDATE keeps the replaced
                # value's `by` and writes the tombstone body as a row at rev + 1.
                by = params["by"] if "by = {by:String}" in sql else cur[1]
                self.keys[key] = (cur[0] + 1, by, cur[2], params["body"])
        elif key in self.keys and self.keys[key][0] == params["rev"]:
            del self.keys[key]

    def rows(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k in sorted(self.store_keys):
            rev, by, gen, body = self.keys[k]
            out += state.flatten(StoreKey(k, rev, gen, by, json.loads(body)))
        return out

    def by_namespace(self) -> dict[str, dict[str, Any]]:
        return {str(r["namespace"]): r for r in self.rows()}


def with_control_state(ch: Any) -> Any:
    """`ch` (a client double) answering the statements over `loom.control_state` from
    `ch.control_state` (a `ControlStateSql`) and the reads table with nothing, and the rest as
    it did."""
    ch.control_state = cs = ControlStateSql()
    q1, qa, ex = ch.query_one, ch.query_all, ch.execute

    async def query_one(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "loom.control_state" in sql and "{key:String}" in sql:
            return cs.query_one(sql, params or {})
        return await q1(sql, params)

    async def query_all(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "loom.control_state" in sql and "{prefix:String}" in sql:
            return cs.query_all(sql, params or {})
        if "loom.code_store_reads" in sql:
            return []
        return await qa(sql, params)

    async def execute(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if "loom.control_state" in sql and "{key:String}" in sql:
            return cs.execute(sql, params or {})
        if "loom.code_store_reads" in sql:
            return None
        return await ex(sql, params, **kw) if kw else await ex(sql, params)

    ch.query_one, ch.query_all, ch.execute = query_one, query_all, execute
    return ch
