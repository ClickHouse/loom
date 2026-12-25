"""The text index code.search's lexical leg answers its token lookups from.

loom.code_chunks keeps one text index on `lexemes`, split on the spaces the writer joins a
chunk's tokens with (server/code/domain/extract/tokenize.py), so an underscore identifier is
one token. The leg puts every lookup in its WHERE, where ClickHouse answers it from the
index, and its score reuses those answers: on a part that carries the index the plan reads
no `lexemes`. A part written before the index answers the same from the column until the
index is built out of band, and ops.health's `code_text_indexes` check warns meanwhile.
Under FINAL the leg reads, for each range the index keeps, the other parts' rows of the same
keys (`use_skip_indexes_if_final_exact_mode`), so its lookups decide on each key's newest
version though a restore writes new `lexemes`: the versioned tables below check it."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from server.code.domain.extract.tokenize import code_tokens, lexemes_text
from server.code.store.index import CodeRepo
from server.core.schema import build_check
from server.insights.api.models_ops import OpsHealthInput
from server.insights.app import ops as ops_mod
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, SentCH, ddl, run

INDEX = "idx_code_chunks_lexeme_tokens"
INDEX_DDL = f"INDEX {INDEX} lexemes TYPE text(tokenizer = splitByString) GRANULARITY 100000000"
# A part written before migration 413: after its drop, no text index on lexemes.
BEFORE = ddl("code_chunks").replace(f",\n    {INDEX_DDL}", "")
local_only = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def test_lexemes_carries_one_text_index_split_on_spaces() -> None:
    table = ddl("code_chunks")
    assert INDEX_DDL in table
    assert table.count(" lexemes TYPE ") == 1
    # Built in merges: an excluded index would cover only unmerged parts.
    excluded = table.partition("exclude_materialize_skip_indexes_on_merge")[2].split("\n")[0]
    assert INDEX not in excluded


def _row(path: str, text: str) -> str:
    cid = uuid.uuid5(uuid.NAMESPACE_URL, path)
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, lexemes, embedding) VALUES "
        f"('o', 'n', 'm', '{path}', '{cid}', '', '{lexemes_text(text)}', "
        "arrayResize([0.1], 3072, 0.1))"
    )


ROWS = [
    _row("src/init.py", "def __init__(self): pass"),
    _row("src/parts.py", "init self"),
    _row("src/quota.py", "quota_key = parse_quota_key(raw)"),
    _row("src/other.py", "unrelated words"),
]

INDEXED = ["SET enable_quantized_codec = 1", ddl("code_chunks"), *ROWS]
# Between the migration's drop and its add, lexemes has no text index at all.
WINDOW = ["SET enable_quantized_codec = 1", BEFORE, *ROWS]
UNINDEXED = [*WINDOW, f"ALTER TABLE loom.code_chunks ADD {INDEX_DDL}"]


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None, **_: Any
    ) -> Any:
        self.calls.append((sql, dict(params or {}), dict(settings or {})))
        return []


async def _leg(ch: Any) -> list[tuple[str, float]]:
    tokens = code_tokens("__init__ parse_quota_key")
    rows = await CodeRepo(ch).lexical_search_chunks(
        "o", "n", "m", tokens, [1.0 + i for i in range(len(tokens))]
    )
    return [(r["path"], r["lex_score"]) for r in rows]


async def _counts(ch: Any) -> dict[str, int]:
    return await CodeRepo(ch).lexical_candidate_counts("o", ["n"], "m", code_tokens("__init__"))


@local_only
@pytest.mark.parametrize("statement", [_leg, _counts])
async def test_the_statements_read_their_lookups_off_the_index_and_no_lexemes(
    statement: Any,
) -> None:
    """Fails when a statement reads `lexemes` under the settings it sends, or leaves the
    skip indexes under FINAL to the server's default: with them off it reads `lexemes`."""
    recorder = _Recorder()
    await statement(recorder)
    ((sql, params, sent),) = recorder.calls
    assert sent["query_plan_direct_read_from_text_index"] == 1
    assert sent["use_skip_indexes_if_final"] == 1

    def read(settings: dict[str, Any]) -> str:
        explain = "EXPLAIN actions = 1 " + sql
        plan = [r["explain"] for r in run(INDEXED, explain, params, settings=settings)]
        at = next(
            i for i, line in enumerate(plan) if "ReadFromMergeTree (loom.code_chunks)" in line
        )
        return next(line for line in plan[at:] if "Output:" in line)

    assert f"__text_index_{INDEX}_hasAnyTokens" in read(sent)
    assert "lexemes" not in read(sent)
    assert "lexemes" in read({**sent, "use_skip_indexes_if_final": 0})


@local_only
async def test_a_part_written_before_the_index_gives_the_same_rows_and_counts() -> None:
    assert INDEX not in BEFORE
    found = await _leg(SentCH(*INDEXED))
    # `init` alone is not the token `__init__`
    assert [path for path, _ in found] == ["src/quota.py", "src/init.py"]
    assert await _leg(SentCH(*UNINDEXED)) == found
    assert await _counts(SentCH(*INDEXED)) == {"n": 1}
    assert await _counts(SentCH(*UNINDEXED)) == {"n": 1}


# Key n holds `gamma` when n % 5 = 4, else `alpha beta` when n % 3 = 0, else `alpha`.
LEXEMES = "multiIf(number % 5 = 4, 'gamma', number % 3 = 0, 'alpha beta', 'alpha')"
# A restored key holds `gamma` when n % 3 = 0, else `alpha beta`: the writer computes a
# restored chunk's lexemes afresh, and the callers they name may have changed meanwhile.
RESTORED = "multiIf(number % 3 = 0, 'gamma', 'alpha beta')"


def _versions(
    first: int,
    end: int,
    version: int,
    *,
    where: str = "1",
    dead: bool = False,
    lexemes: str = LEXEMES,
) -> str:
    """Version `version` of keys `first` to `end - 1`, those `where` keeps, holding
    `lexemes`; `dead` writes tombstones, which copy the lexemes of the version before."""
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, lexemes, context_description, tombstoned_at, version, embedding) "
        "SELECT 'o', 'n', 'm', concat('src/', leftPad(toString(number), 4, '0'), '.py'), "
        "toUUID(concat('00000000-0000-0000-0000-', leftPad(toString(number), 12, '0'))), "
        f"lexemes, lexemes, 'v{version}', {'toDateTime(1)' if dead else 'NULL'}, {version}, "
        "arrayResize([0.1], 3072, 0.1) "
        f"FROM (SELECT number, {lexemes} AS lexemes FROM numbers({first}, {end - first})) "
        f"WHERE {where}"
    )


# Four unmerged parts: keys 0-599 written before the index, then tombstones of the even keys
# under 300, new versions of keys 300-599 with new keys 600-899, and a restore of every
# fourth key under 100 with new lexemes, all three carrying the index.
VERSIONED = [
    "SET enable_quantized_codec = 1",
    BEFORE,
    "SYSTEM STOP MERGES loom.code_chunks",
    _versions(0, 600, 1),
    f"ALTER TABLE loom.code_chunks ADD {INDEX_DDL}",
    _versions(0, 300, 2, where="number % 2 = 0", dead=True),
    _versions(300, 900, 2),
    _versions(0, 100, 3, where="number % 4 = 0", lexemes=RESTORED),
]


def _newest(pool: int) -> list[tuple[str, float, str]]:
    """The leg's rows for `alpha` (idf 1) and `beta` (idf 2) over VERSIONED, worked out from
    its keys: each live key's newest version, best score first, then by path."""
    rows = []
    for n in range(900):
        restored = n < 100 and n % 4 == 0
        if n < 300 and n % 2 == 0 and not restored:
            continue
        if restored:
            score = 0.0 if n % 3 == 0 else 3.0
        else:
            score = 0.0 if n % 5 == 4 else 3.0 if n % 3 == 0 else 1.0
        version = "v3" if restored else "v2" if n >= 300 else "v1"
        if score:
            rows.append((f"src/{n:04}.py", score, version))
    return sorted(rows, key=lambda r: (-r[1], r[0]))[:pool]


@local_only
@pytest.mark.parametrize("pool", [50, 1000])
async def test_versions_across_parts_with_and_without_the_index_rank_as_the_column_does(
    pool: int,
) -> None:
    recorder = _Recorder()
    await CodeRepo(recorder).lexical_search_chunks(
        "o", "n", "m", ["alpha", "beta"], [1.0, 2.0], pool=pool
    )
    ((sql, params, sent),) = recorder.calls
    direct = run(VERSIONED, sql, params, settings=sent)
    skip_index = {"query_plan_direct_read_from_text_index": 0}
    skip_only = run(VERSIONED, sql, params, settings=skip_index)
    found = [(r["path"], r["lex_score"], r["context_description"]) for r in direct]
    assert found == _newest(pool)
    assert direct == skip_only
    assert len(_newest(1000)) > 50  # more matches than the smaller pool


# Keys under 100 with n % 12 = 0 first hold `alpha beta` (or `gamma`, n % 5 = 4), in a part
# written before the index, then a restore holding `gamma`, alone in a part the index skips
# for `alpha` and `beta`: what is left once a merge folds their tombstone into that part.
_FOLDED = "number < 100 AND number % 12 = 0"
FOLDED = [
    "SET enable_quantized_codec = 1",
    BEFORE,
    "SYSTEM STOP MERGES loom.code_chunks",
    _versions(0, 100, 1, where=_FOLDED),
    f"ALTER TABLE loom.code_chunks ADD {INDEX_DDL}",
    _versions(0, 100, 3, where=_FOLDED, lexemes=RESTORED),
]


@local_only
async def test_no_older_version_is_served_beside_a_part_the_index_skips() -> None:
    """Fails when the leg or its count serves a key's older version that holds a token while
    its newest, which holds none, sits in a part the index skips: the statements read every
    version of the keys the index keeps, and with that setting off they serve the older."""
    recorder = _Recorder()
    await CodeRepo(recorder).lexical_search_chunks(
        "o", "n", "m", ["alpha", "beta"], [1.0, 2.0], pool=50
    )
    ((sql, params, sent),) = recorder.calls
    exact = "use_skip_indexes_if_final_exact_mode"
    assert sent[exact] == 1  # not left to the server's default
    assert run(FOLDED, sql, params, settings=sent) == []
    stale = run(FOLDED, sql, params, settings={**sent, exact: 0})
    held = [f"src/{n:04}.py" for n in (0, 12, 36, 48, 60, 72, 96)]  # `alpha beta` first
    assert [r["path"] for r in stale] == held

    def counts(ch: LocalCH) -> Any:
        return CodeRepo(ch).lexical_candidate_counts("o", ["n"], "m", ["alpha"])

    assert await counts(SentCH(*FOLDED)) == {}
    # LocalCH drops the settings the statement is sent with
    direct = "SET query_plan_direct_read_from_text_index = 1"
    assert await counts(LocalCH(*FOLDED, direct, f"SET {exact} = 0")) == {"n": len(held)}


@local_only
@pytest.mark.parametrize("cap", [50, 1000])
async def test_the_candidate_count_over_versions_across_parts_counts_as_the_column_does(
    cap: int,
) -> None:
    def counts(ch: LocalCH) -> Any:
        return CodeRepo(ch).lexical_candidate_counts("o", ["n"], "m", ["alpha", "beta"], cap=cap)

    direct = await counts(SentCH(*VERSIONED))
    # LocalCH drops the settings the statement is sent with
    skip_only = await counts(LocalCH(*VERSIONED, "SET query_plan_direct_read_from_text_index = 0"))
    assert direct == skip_only == {"n": min(cap, len(_newest(1000)))}


@local_only
@pytest.mark.parametrize(
    "setup, tokens",
    [
        (VERSIONED, ["beta", "gamma"]),
        (INDEXED, ["__init__", "quota_key"]),
        (UNINDEXED, ["__init__", "quota_key"]),
        (WINDOW, ["__init__", "quota_key"]),
    ],
)
def test_the_previous_builds_gate_admits_every_row_holding_a_token_whole(
    setup: list[str], tokens: list[str]
) -> None:
    """The rolling-upgrade rule "Code search's text index split on spaces": N-1 gates on
    its tokens joined by spaces, which a column with no text index splits on
    non-alphanumerics, as it does the column."""
    sql = "SELECT path FROM loom.code_chunks FINAL WHERE tombstoned_at IS NULL AND {gate}"
    gate = run(setup, sql.format(gate="hasAnyTokens(lexemes, {q:String})"), {"q": " ".join(tokens)})
    whole = run(
        setup,
        sql.format(gate="hasAnyTokens(lexemes, {t:Array(String)}, 'splitByString')"),
        {"t": tokens},
    )
    assert whole and {r["path"] for r in gate} >= {r["path"] for r in whole}


@local_only
def test_the_probe_counts_the_parts_without_the_index() -> None:
    probe = build_check.index_probe_sql("loom.code_chunks", "lexemes", in_partition=False)
    versioned = run(VERSIONED, probe)[0]["explain"]
    assert build_check.parts_lacking_index(versioned, INDEX) == 1
    built = run(INDEXED, probe)[0]["explain"]
    assert build_check.parts_lacking_index(built, INDEX) == 0


class _ProbeCH:
    """The index's probe keeps `lacking` parts past it."""

    def __init__(self, lacking: int = 0, fails: bool = False) -> None:
        self.lacking, self.fails = lacking, fails

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if self.fails:
            raise RuntimeError("EXPLAIN is not allowed")
        assert "FROM loom.code_chunks" in sql and "hasAnyTokens(lexemes," in sql
        skip = {"Type": "Skip", "Name": INDEX, "Selected Parts": self.lacking}
        plan = [{"Plan": {"Node Type": "ReadFromMergeTree", "Indexes": [skip]}}]
        return [{"explain": json.dumps(plan)}]


async def test_the_health_check_is_ok_when_every_part_carries_the_index() -> None:
    assert ops_mod.CODE_TEXT_INDEXES == {INDEX: "lexemes"}
    assert f"--table code_chunks --index {INDEX}" in ops_mod.CODE_TEXT_BUILD_COMMAND
    check = await ops_mod._code_text_index_check(_ProbeCH())
    assert (check.name, check.status, check.repair) == ("code_text_indexes", "ok", "")


async def test_an_old_part_without_the_index_warns_with_the_build_command() -> None:
    check = await ops_mod._code_text_index_check(_ProbeCH(lacking=3))
    assert check.status == "warn" and f"{INDEX} (3)" in check.detail
    assert check.data["parts_lacking"] == {INDEX: 3}
    assert ops_mod.CODE_TEXT_BUILD_COMMAND in check.repair


async def test_a_probe_that_fails_is_a_fail_check() -> None:
    check = await ops_mod._code_text_index_check(_ProbeCH(fails=True))
    assert (check.name, check.status) == ("code_text_indexes", "fail")
    assert "migration 413" in check.repair


class _HealthCH(_ProbeCH):
    """The whole health op's client: the code index's probe keeps `lacking` parts past it,
    and every other statement answers nothing."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "FROM loom.code_chunks" in sql and "hasAnyTokens(lexemes," in sql:
            return await super().query_all(sql, params)
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        return None


async def test_the_health_op_answers_the_code_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `ops.health` leaves the code text-index check out of its answer."""
    import server.core.ch as ch_mod

    monkeypatch.setattr(ch_mod, "get_client", lambda: _HealthCH(lacking=2))
    out = await ops_mod.handle_ops_health(OpsHealthInput(org="o"))
    check = next(c for c in out.checks if c.name == "code_text_indexes")
    assert check.status == "warn" and f"{INDEX} (2)" in check.detail
