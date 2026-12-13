from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.errors import LoomServerError
from server.memory.api.models_search import MemorySearchInput, MemorySearchTraceInput
from server.memory.app.entity_resolution import lookup_canonical_entities
from tests.unit.ch_fake import RecordingCH


def _ch() -> RecordingCH:
    """A client that answers the read of the rows with none unless a case routes it."""
    return RecordingCH(strict=False)


@pytest.mark.parametrize(
    "model", [MemorySearchInput, MemorySearchTraceInput], ids=["search", "trace"]
)
@pytest.mark.parametrize("count", [0, 1, 64], ids=["empty", "one", "raw64"])
def test_supported_entity_filter_keeps_input_order(
    model: type[MemorySearchInput], count: int
) -> None:
    entities = [f"entity{i:03d}" for i in reversed(range(count))]

    request = model(org="o", namespace="n", query="q", entity_filter=entities)

    assert request.entity_filter == entities
    assert request.model_dump()["entity_filter"] == entities


@pytest.mark.parametrize(
    "model", [MemorySearchInput, MemorySearchTraceInput], ids=["search", "trace"]
)
@pytest.mark.parametrize("repeated", [False, True], ids=["distinct", "repeated"])
def test_entity_filter_refuses_raw65_before_deduplication(
    model: type[MemorySearchInput], repeated: bool
) -> None:
    entities = ["same"] * 65 if repeated else [f"entity{i:03d}" for i in range(65)]

    with pytest.raises(PydanticValidationError) as raised:
        model(org="o", namespace="n", query="q", entity_filter=entities)

    errors = raised.value.errors(include_url=False)
    assert len(errors) == 1
    assert errors[0]["loc"] == ("entity_filter",)
    assert errors[0]["type"] == "too_long"
    assert errors[0]["ctx"]["max_length"] == 64
    assert errors[0]["ctx"]["actual_length"] == 65


def _alias_reads(ch: RecordingCH) -> list:
    """The reads of the alias map; a spelling the map lacks adds a read of the rows."""
    return [c for c in ch.calls if "entity_canonical_map" in c.sql]


async def test_empty_entity_lookup_does_not_read() -> None:
    ch = _ch()

    async with asyncio.timeout(5):
        result = await lookup_canonical_entities(ch, org="o", namespaces=["n"], entity_texts=[])

    assert result == []
    assert ch.calls == []


async def test_alias_lookup_keeps_cited_order_scope_and_sorted_new_aliases() -> None:
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        [
            {"canonical_text": "zoey"},
            {"canonical_text": "aaron"},
            {"canonical_text": "zoey"},
            {"canonical_text": "noah"},
        ],
    )

    async with asyncio.timeout(5):
        result = await lookup_canonical_entities(
            ch,
            org="o",
            namespaces=["z", "a", "z"],
            entity_texts=["noah", "aurora", "bart", "noah"],
        )

    assert result == ["noah", "aurora", "bart", "aaron", "zoey"]
    assert len(_alias_reads(ch)) == 1
    call = ch.calls[0]
    assert call.kind == "query_all"
    assert call.params == {
        "org": "o",
        "namespaces": ["a", "z"],
        # Then the other spellings of the names ("aurora" has none: the noun lexicon stores
        # it singular); none is held here, so none joins the filter.
        "mentions": ["aurora", "bart", "barts", "noah", "noahs"],
    }
    assert "org = {org:String}" in call.sql
    assert "namespace IN {namespaces:Array(String)}" in call.sql
    assert "tombstoned_at IS NULL" in call.sql


async def test_alias_union_accepts_exactly256_and_preserves_order() -> None:
    aliases = [f"commit:alias{i:03d}" for i in range(255)]
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        [{"canonical_text": value} for value in reversed(aliases)],
    )

    async with asyncio.timeout(5):
        result = await lookup_canonical_entities(
            ch, org="o", namespaces=["n"], entity_texts=["noah"]
        )

    assert result == ["noah", *aliases]
    assert len(result) == 256
    assert len(_alias_reads(ch)) == 1


async def test_alias_rows256_are_allowed_when_union_stays256() -> None:
    aliases = [f"commit:alias{i:03d}" for i in range(255)]
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        [{"canonical_text": value} for value in ["noah", *aliases]],
    )

    async with asyncio.timeout(5):
        result = await lookup_canonical_entities(
            ch, org="o", namespaces=["n"], entity_texts=["noah"]
        )

    assert result == ["noah", *aliases]
    assert len(result) == 256
    assert len(_alias_reads(ch)) == 1


async def test_alias_union257_refuses_instead_of_truncating_or_returning_raw() -> None:
    aliases = [f"commit:alias{i:03d}" for i in range(256)]
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        [{"canonical_text": value} for value in aliases],
    )

    with pytest.raises(LoomServerError) as raised:
        async with asyncio.timeout(5):
            await lookup_canonical_entities(ch, org="o", namespaces=["n"], entity_texts=["noah"])

    assert raised.value.code == "VECTOR_INPUT_TOO_LARGE"
    assert len(ch.calls) == 1, "a map over the bound skips the read of the rows"
    assert all(call.kind == "query_all" for call in ch.calls)


async def test_alias_rows257_refuse_even_if_normalization_would_fit() -> None:
    # Distinct database strings can normalize to the same entity. A full sentinel
    # page cannot prove that omitted aliases would fit the effective bound.
    aliases = ["same", " Same ", "SAME", *[f"commit:alias{i:03d}" for i in range(254)]]
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        [{"canonical_text": value} for value in aliases],
    )

    with pytest.raises(LoomServerError) as raised:
        async with asyncio.timeout(5):
            await lookup_canonical_entities(ch, org="o", namespaces=["n"], entity_texts=["noah"])

    assert raised.value.code == "VECTOR_INPUT_TOO_LARGE"
    assert len(aliases) == 257
    assert len(set(aliases)) == 257
    assert len(_alias_reads(ch)) == 1


async def test_alias_read_requests_distinct_rows_and_the257_sentinel() -> None:
    ch = _ch().on("FROM loom.entity_canonical_map", [])

    async with asyncio.timeout(5):
        result = await lookup_canonical_entities(
            ch, org="o", namespaces=["n"], entity_texts=["noah"]
        )

    assert result == ["noah"]
    assert len(_alias_reads(ch)) == 1
    call = ch.calls[0]
    sql = " ".join(call.sql.split())
    assert "SELECT DISTINCT canonical_text" in sql
    assert "LIMIT 257" in sql


async def test_ordinary_alias_backend_failure_retains_existing_raw_order() -> None:
    def unavailable(sql: str, params: dict) -> list[dict]:
        raise RuntimeError("alias reader unavailable")

    ch = _ch().on("FROM loom.entity_canonical_map", unavailable)

    async with asyncio.timeout(5):
        result = await lookup_canonical_entities(
            ch, org="o", namespaces=["n"], entity_texts=["noah", "aurora", "noah"]
        )

    assert result == ["noah", "aurora"]
    assert len(_alias_reads(ch)) == 1


async def test_a_spelling_the_namespace_holds_joins_the_filter_after_the_given_names() -> None:
    # The lexicon keeps "repos" (a word it does not know): rows can say "repo" or "repos",
    # and a row can hold "Tomas" as "toma". A write that resolves its entities maps each
    # one, so the alias read tells which spellings the namespace holds.
    held = {"repo": "repo", "repos": "repos", "toma": "toma", "noah": "noah", "noahs": "noah"}

    def canonical_of(sql: str, params: dict) -> list[dict]:
        return [{"canonical_text": held[m]} for m in params["mentions"] if m in held]

    ch = _ch().on("FROM loom.entity_canonical_map", canonical_of)
    for given, effective in (
        (["repos"], ["repos", "repo"]),
        (["Repo"], ["repo", "repos"]),
        (["Tomas", "zed"], ["tomas", "zed", "toma"]),
        (["repo", "repos"], ["repo", "repos"]),
        (["noah"], ["noah"]),  # "noahs" is held as an alias of "noah"
        (["bart"], ["bart"]),  # "barts" is held nowhere
    ):
        async with asyncio.timeout(5):
            out = await lookup_canonical_entities(ch, org="o", namespaces=["n"], entity_texts=given)
        assert out == effective, given
    maps = _alias_reads(ch)
    assert maps[2].params["mentions"] == ["toma", "tomas", "zed"]  # "zed" is a noun
    assert len(maps) == 6, "one alias read per lookup"
    # A spelling that is no canonical text of the map is looked for on the rows.
    rows = [c.params["spellings"] for c in ch.calls if "memory_embeddings" in c.sql]
    assert rows == [["noahs"], ["barts"]]


async def test_a_spelling_only_a_searchable_row_holds_joins_the_filter() -> None:
    # The extraction worker sets `entities` on a row without mapping them: the map is
    # empty and the row says "toma".
    ch = (
        _ch()
        .on("FROM loom.entity_canonical_map", [])
        .on(
            "FROM loom.memory_embeddings",
            lambda sql, params: [{"entity": s} for s in params["spellings"] if s == "toma"],
        )
    )
    async with asyncio.timeout(5):
        out = await lookup_canonical_entities(
            ch, org="o", namespaces=["n"], entity_texts=["Tomas", "repos"]
        )
    assert out == ["tomas", "repos", "toma"]
    assert ch.calls[1].params == {
        "org": "o",
        "namespaces": ["n"],
        "spellings": ["toma", "repo"],
        "n": 2,
    }
    assert "LIMIT {n:UInt32}" in ch.calls[1].sql


async def test_a_failed_read_of_the_rows_keeps_the_mapped_entities() -> None:
    def refuse(sql: str, params: dict) -> list[dict]:
        raise RuntimeError("down")

    ch = (
        _ch()
        .on("FROM loom.entity_canonical_map", [{"canonical_text": "repo"}])
        .on("FROM loom.memory_embeddings", refuse)
    )
    async with asyncio.timeout(5):
        out = await lookup_canonical_entities(
            ch, org="o", namespaces=["n"], entity_texts=["Tomas", "repos"]
        )
    assert out == ["tomas", "repos", "repo"]


@pytest.mark.parametrize(("aliases", "fits"), [(254, True), (255, False)])
async def test_a_held_spelling_counts_toward_the_effective_bound(aliases: int, fits: bool) -> None:
    names = [f"commit:alias{i:03d}" for i in range(aliases)]
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        [{"canonical_text": value} for value in ["repo", *names]],
    )
    lookup = lookup_canonical_entities(ch, org="o", namespaces=["n"], entity_texts=["repos"])
    if fits:
        async with asyncio.timeout(5):
            assert await lookup == ["repos", "repo", *names]
    else:
        with pytest.raises(LoomServerError) as raised:
            async with asyncio.timeout(5):
                await lookup
        assert raised.value.code == "VECTOR_INPUT_TOO_LARGE"
    assert len(_alias_reads(ch)) == 1


async def test_a_failed_alias_read_keeps_the_given_names_without_other_spellings() -> None:
    def unavailable(sql: str, params: dict) -> list[dict]:
        raise RuntimeError("alias reader unavailable")

    ch = _ch().on("FROM loom.entity_canonical_map", unavailable)
    async with asyncio.timeout(5):
        out = await lookup_canonical_entities(ch, org="o", namespaces=["n"], entity_texts=["repos"])
    assert out == ["repos"]


async def test_the_aggregate_term_keeps_the_spellings_the_namespace_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.memory.app.search import computed

    held = {"repos": ["repos", "repo"], "bike": ["bike", "bike gear"]}
    ch = _ch().on(
        "FROM loom.entity_canonical_map",
        lambda sql, params: [
            {"canonical_text": c} for m in params["mentions"] for c in held.get(m, [])
        ],
    )
    monkeypatch.setattr(computed, "get_client", lambda: ch)
    scope = SimpleNamespace(org="o", namespace="n")
    assert await computed._canonical_terms(scope, "repos") == ["repos", "repo"]
    assert await computed._canonical_terms(scope, "bike") == ["bike", "bike gear"]
