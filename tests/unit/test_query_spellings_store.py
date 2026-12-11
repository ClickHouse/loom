"""The spelling lookup's statements: each read bounded, each refusal scoped to
its own word, and the counts `pick_spellings` decides on."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from server.memory.domain.query_spelling import pick_spellings
from server.memory.domain.search_types import SearchQuery
from server.memory.store.query_spellings import spelling_rows

TOO_MANY_ROWS = Exception(
    "Code: 158. DB::Exception: Limit for rows (controlled by 'max_rows_to_read' setting) "
    "exceeded. (TOO_MANY_ROWS)"
)


def _row(key: str, spellings: list[str], version: int = 1, tok: int = 0) -> dict[str, Any]:
    return {
        "tok": tok,
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "scope": "private",
        "embedding_model": "m",
        "memory_key": key,
        "version": version,
        "spellings": spellings,
    }


class FakeCH:
    """Answers each statement by its kind; records them in order."""

    def __init__(
        self,
        cased: list[dict[str, Any]],
        plain: dict[str, int] | BaseException | None = None,
        newer: dict[str, int] | BaseException | None = None,
    ) -> None:
        self.cased, self.plain, self.newer = cased, plain or {}, newer or {}
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        if "content_excerpt_cased" in sql:
            return self.cased
        if "content_excerpt_plain" in sql:
            if isinstance(self.plain, BaseException):
                raise self.plain
            return [{"spelling": s, "n": n} for s, n in self.plain.items()]
        if isinstance(self.newer, BaseException):
            raise self.newer
        wanted = {k[-1] for k in params["keys"]}
        return [
            {**_row(k, []), "newest": v}
            for k, v in self.newer.items()
            if k in wanted and v > params["min_version"]
        ]


def _q() -> SearchQuery:
    return SearchQuery(
        org="o",
        namespace="ns",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=[],
        top_k=0,
    )


def _run(ch: FakeCH, tokens: list[str]) -> dict[str, int]:
    return asyncio.run(spelling_rows(ch, _q(), tokens))


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql)


def test_the_cased_read_gates_on_the_cased_index_with_bounded_settings():
    ch = FakeCH([])
    assert _run(ch, ["datalakecatalog", "json"]) == {}
    ((sql, params),) = ch.statements
    flat = _flat(sql)
    assert flat.count("FROM loom.memory_embeddings AS e FINAL") == 2
    assert params["t0"] == "datalakecatalog" and params["t1"] == "json"
    # The substring test is the only PREWHERE condition, so a part that does
    # not store the word columns computes them only for rows holding the word.
    for i in (0, 1):
        assert (
            f"PREWHERE multiSearchAnyCaseInsensitive(e.content_excerpt, [{{t{i}:String}}]) WHERE"
            in flat
        )
        assert f"hasAnyTokens(e.content_excerpt_cased, [{{t{i}:String}}])" in flat
    assert "e.namespace = {ns:String}" in flat
    assert flat.count("LIMIT 64)") == 2
    for setting in (
        "use_skip_indexes_if_final = 1",
        "use_skip_indexes_if_final_exact_mode = 0",
        "query_plan_direct_read_from_text_index = 0",
        "max_threads = 2",
        "max_block_size = 256",
        "max_execution_time = 0.15",
        "timeout_overflow_mode = 'break'",
    ):
        assert setting in flat.rsplit("SETTINGS", 1)[1], setting
    assert "read_overflow_mode" not in flat
    assert "e.version AS version" in flat and "e.memory_key AS memory_key" in flat


def test_no_candidate_means_one_statement():
    ch = FakeCH([_row("k1", ["DataLakeCatalog"])])
    assert _run(ch, ["datalakecatalog"]) == {"DataLakeCatalog": 1}
    assert len(ch.statements) == 1


def test_a_candidate_reads_plain_capped_then_checks_only_the_keys_it_needs():
    rows = [_row(f"k{i}", ["DataLakeCatalog"]) for i in range(5)]
    ch = FakeCH(rows, plain={"datalakecatalog": 1})
    got = _run(ch, ["datalakecatalog"])
    assert got == {"DataLakeCatalog": 2, "datalakecatalog": 1}
    assert pick_spellings(["datalakecatalog"], got) == {"datalakecatalog": "DataLakeCatalog"}
    _, (plain_sql, plain_params), (check_sql, check_params) = ch.statements
    flat = _flat(plain_sql)
    assert "hasAnyTokens(e.content_excerpt_plain, [{t:String}])" in flat
    assert "PREWHERE multiSearchAnyCaseInsensitive(e.content_excerpt, [{t:String}]) WHERE" in flat
    assert "LIMIT 3 )" in flat  # 5 // LEAD + 1
    assert "max_rows_to_read = 65536" in flat and "read_overflow_mode = 'throw'" in flat
    assert plain_params["t"] == "datalakecatalog" and plain_params["T"] == "Datalakecatalog"
    # One plain use needs LEAD x 1 current rows: two keys are checked, not five.
    flat = _flat(check_sql)
    assert "max(version)" in flat and "FINAL" not in flat and "content_excerpt" not in flat
    assert "max_rows_to_read = 262144, read_overflow_mode = 'throw'" in flat
    assert [k[-1] for k in check_params["keys"]] == ["k0", "k1"]


def test_a_superseded_row_does_not_vote():
    rows = [_row("k1", ["DataLakeCatalog"]), _row("k2", ["DataLakeCatalog"])]
    ch = FakeCH(rows, newer={"k1": 2})
    got = _run(ch, ["datalakecatalog"])
    assert got == {"DataLakeCatalog": 1}
    assert pick_spellings(["datalakecatalog"], got) == {}


def test_a_stale_key_among_the_first_checks_the_rest():
    rows = [_row(f"k{i}", ["DataLakeCatalog"]) for i in range(1, 4)]
    ch = FakeCH(rows, newer={"k1": 2})
    got = _run(ch, ["datalakecatalog"])
    assert got == {"DataLakeCatalog": 2}
    assert [[k[-1] for k in p["keys"]] for _, p in ch.statements[2:]] == [["k1", "k2"], ["k3"]]


def test_a_capped_cased_read_caps_the_plain_read_at_33():
    rows = [_row(f"k{i}", ["JSON"]) for i in range(64)]
    ch = FakeCH(rows, plain={"json": 33})
    got = _run(ch, ["json"])
    assert got == {"JSON": 64, "json": 33}
    assert pick_spellings(["json"], got) == {}
    # The plain uses decide: no version check.
    assert len(ch.statements) == 2
    assert "LIMIT 33 )" in _flat(ch.statements[1][0])


def test_a_refused_plain_read_keeps_its_word_only():
    rows = [_row(f"k{i}", ["DataLakeCatalog"]) for i in range(5)]
    rows += [_row(f"j{i}", ["JSON"], tok=1) for i in range(3)]

    class OnePlainRefused(FakeCH):
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "content_excerpt_plain" in sql and params["t"] == "datalakecatalog":
                self.statements.append((sql, params))
                raise TOO_MANY_ROWS
            return await super().query_all(sql, params)

    ch = OnePlainRefused(rows)
    got = _run(ch, ["datalakecatalog", "json"])
    assert got == {"DataLakeCatalog": 5, "datalakecatalog": 3, "JSON": 2}
    assert pick_spellings(["datalakecatalog", "json"], got) == {"json": "JSON"}
    # Two words share the plain bound and the key bound.
    plain = [_flat(s) for s, _ in ch.statements if "content_excerpt_plain" in s]
    assert all("max_rows_to_read = 32768" in s for s in plain)
    checks = [_flat(s) for s, _ in ch.statements if "max(version)" in s]
    assert checks and all("max_rows_to_read = 131072" in s for s in checks)


def test_a_refused_version_check_keeps_its_word():
    rows = [_row(f"k{i}", ["DataLakeCatalog"]) for i in range(5)]
    ch = FakeCH(rows, newer=TOO_MANY_ROWS)
    got = _run(ch, ["datalakecatalog"])
    assert "DataLakeCatalog" not in got
    assert pick_spellings(["datalakecatalog"], got) == {}


@pytest.mark.parametrize("failing", ["plain", "newer"])
def test_any_other_error_still_raises(failing):
    rows = [_row(f"k{i}", ["DataLakeCatalog"]) for i in range(5)]
    boom = Exception("Code: 241. DB::Exception: Memory limit exceeded. (MEMORY_LIMIT_EXCEEDED)")
    ch = FakeCH(rows, **{failing: boom})
    with pytest.raises(Exception, match="MEMORY_LIMIT_EXCEEDED"):
        _run(ch, ["datalakecatalog"])
