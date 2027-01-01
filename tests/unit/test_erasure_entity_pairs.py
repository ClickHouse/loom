"""The erasure of entity pair rows: a namespace erasure deletes the namespace's rows; a
user erasure writes each row the user wrote or revoked once more without them, its flags
worked out in the inner query, fails when it wrote other than it read, then deletes the
older versions; and the census counts the rows by the decision principal predicate and the
user's person keys."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.erasure.app import saga_steps
from server.erasure.store import census, steps_ledgers
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store.predicates import DECISION_PERSON, ENTITY_PAIR_PERSON, label_actors
from server.memory.domain.entity_suggest import PairEvidence
from server.memory.store import entity_pairs
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_AT = datetime(2026, 1, 1)


def test_the_scrub_works_out_its_flags_in_the_inner_query() -> None:
    sql = " ".join(steps_ledgers.ENTITY_PAIRS_SCRUB.split())
    outer, inner = sql.split(" FROM (", 1)
    assert "AS _a" in inner and "AS _r" in inner
    assert "actor IN {label_actors" not in outer and "revoked_by IN {label_actors" not in outer
    assert "SELECT * EXCEPT (_a, _r) REPLACE (" in outer
    assert "FROM loom.entity_pairs FINAL" in inner


class _Short(RecordingCH):
    """A store whose rewrite writes one row fewer than the count read."""

    dedup: list[bool]

    async def execute(  # type: ignore[override]
        self, sql: str, params: dict[str, Any] | None = None, *, dedup: bool = True, **_: Any
    ) -> int:
        self._read("execute", sql, params)
        self.dedup = [*getattr(self, "dedup", []), dedup]
        return 1


async def test_a_rewrite_that_wrote_other_than_it_read_fails_the_step() -> None:
    """The rewrite goes without a deduplication token, since a retry after a cut attempt
    selects other rows; one that wrote fewer rows than it read fails the step."""
    ch = (
        _Short()
        .on("SELECT toUInt64(toUnixTimestamp64Nano(now64(9))) AS v", [{"v": 5}])
        .on("SELECT count() AS n FROM loom.entity_pairs FINAL", [{"n": 2}])
        .on("INSERT INTO loom.entity_pairs", [])
    )
    with pytest.raises(BackendUnavailableError):
        await steps_ledgers.scrub_entity_pairs_by_user("acme", ["ana@example.com"], ch=ch)  # type: ignore[arg-type]
    assert ch.dedup == [False]
    assert not any("DELETE" in c.sql for c in ch.calls)


async def test_the_namespace_step_deletes_by_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    async def delete_scoped(table: str, **kw: Any) -> int:
        seen.append((table, kw["scope_where"], kw["params"]))
        return 3

    monkeypatch.setattr(memory_steps, "delete_scoped", delete_scoped)
    assert await memory_steps.delete_entity_pairs_by_namespace("acme", "eng") == 3
    assert seen == [("loom.entity_pairs", "namespace = {ns:String}", {"ns": "eng"})]


def test_the_census_and_both_sagas_name_the_table() -> None:
    [row] = [s for s in census._CENSUS if s.table == "loom.entity_pairs"]
    assert row.user_pred == ENTITY_PAIR_PERSON and row.sequential
    assert (row.ns_step, row.user_step) == ("entity_pairs.delete", "entity.erase_person")
    user = [name for name, _ in saga_steps.USER_STEPS]
    assert user.index("entity.erase_person") == user.index("entity_decisions.scrub") + 1
    assert "entity_pairs.delete" in [name for name, _ in saga_steps.NAMESPACE_STEPS]


def _row(actor: str, *, decision_id: str = "", version: int = 1, **kw: Any) -> dict[str, Any]:
    e = PairEvidence("service", "entity:service/a", "entity:service/b", "record_record", 0.9)
    row = entity_pairs.pair_row(
        "o",
        kw.pop("namespace", "ns"),
        e,
        co_mentions=0,
        opened_at=_AT,
        version=version,
        actor=actor,
        source_class="direct",
        reason=kw.pop("reason", ""),
    )
    return row | {"decision_id": decision_id} | kw


class _Counted(KeptCH):
    """clickhouse-local answers no written-rows summary: the rewrite's is counted."""

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if not sql.startswith("INSERT INTO loom.entity_pairs SELECT"):
            return await super().execute(sql, params, **kw)
        count = "SELECT count() AS n FROM loom.entity_pairs"
        before = (await self.query_all(count))[0]["n"]
        await super().execute(sql, params, **kw)
        return int((await self.query_all(count))[0]["n"]) - int(before)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_rewrites_their_rows_and_keeps_the_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _Counted(tmp_path, ddl("entity_pairs"))
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: kept)
    await kept.insert(
        "loom.entity_pairs",
        [
            _row("process:entity-resolution"),
            _row("human:ana@example.com", decision_id="d1", state="same", reason="one service"),
            _row(
                "human:bo",
                decision_id="d2",
                state="different",
                reason="two services",
                revoked_by="HUMAN:Ana@Example.com".lower(),
                revoke_reason="merged after all",
                revoked_at=datetime(2026, 2, 1, tzinfo=UTC),
            ),
        ],
    )
    spellings = ["ana@example.com"]
    residue = f"SELECT count() AS n FROM loom.entity_pairs WHERE org = 'o' AND {DECISION_PERSON}"
    params = {"label_actors": label_actors(spellings)}
    assert (await kept.query_all(residue, params))[0]["n"] == 2
    assert await steps_ledgers.scrub_entity_pairs_by_user("o", spellings, ch=kept) == 2  # type: ignore[arg-type]
    assert (await kept.query_all(residue, params))[0]["n"] == 0
    stored = {
        r["decision_id"]: r
        for r in await kept.query_all(
            "SELECT decision_id, toString(state) AS state, actor, reason, revoked_by, "
            "revoke_reason FROM loom.entity_pairs FINAL"
        )
    }
    assert (stored["d1"]["state"], stored["d1"]["actor"], stored["d1"]["reason"]) == (
        "same",
        "<erased>",
        "",
    )
    assert (stored["d2"]["actor"], stored["d2"]["reason"]) == ("human:bo", "two services")
    assert (stored["d2"]["revoked_by"], stored["d2"]["revoke_reason"]) == ("<erased>", "")
    assert stored[""]["actor"] == "process:entity-resolution"
    assert await steps_ledgers.scrub_entity_pairs_by_user("o", spellings, ch=kept) == 0  # type: ignore[arg-type]
    assert await memory_steps.delete_entity_pairs_by_namespace("o", "ns", ch=kept) >= 3  # type: ignore[arg-type]
