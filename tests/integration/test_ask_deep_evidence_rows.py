"""The deep pass of memory.ask opens the turns of the rows its search served, where two
users of one namespace hold a row under the same key, or one user's row was deleted and
written again. In-process against the stores this run reaches; skips without LOOM_CH_HOST.
The model is a fake that records its prompts."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

KEY = "profile/home-city"
QUESTION = "Which city does the user live in?"
TURNS = {
    "alice": "I moved to Lisbon in March, near the river",
    "bob": "I moved to Oslo in May, above the bakery",
}
# Worded differently on purpose: two facts of one sentence shape are read as one fact
# restated, and only the later one is kept.
FACTS = {
    "alice": "The user's home city is Lisbon",
    "bob": "Oslo has been home city for the user since the bakery flat",
}


class _RecordingLLM:
    provider = "fake"
    model = "fake-llm"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **_: Any) -> Any:
        self.prompts.append(user)
        return SimpleNamespace(text=f"The user lives there [{KEY}].")


async def _remember(
    org: str,
    ns: str,
    user: str,
    support_type: str,
    span: int,
    *,
    fact: str = "",
    turn: str = "",
    key: str = KEY,
    agent: str = "a",
) -> str:
    """One user's fact under `key`, linked to the turn it came from, then revised:
    the revision keeps the row's id, so the link still names it. Answers that id."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.evidence import EvidenceInput, link_belief_sources, write_evidence_rows
    from server.memory.app.write import handle_memory_set

    who: dict[str, str] = {"org": org, "namespace": ns, "agent": agent, "user_id": user}
    fact, turn = fact or FACTS[user], turn or TURNS[user]
    row = MemorySetInput(**who, memory_key=key, value=f"Not settled: {fact}")
    written = await handle_memory_set(row)
    [source] = await write_evidence_rows([EvidenceInput(**who, role="user", content=turn)])
    await link_belief_sources(
        org=org,
        namespace=ns,
        memory_links=[(key, str(written.memory_id))],
        evidence_ids=[source.evidence_id],
        evidence_spans_by_memory_key={key: [(source.evidence_id, 0, span)]},
        support_type=support_type,
    )
    await handle_memory_set(row.model_copy(update={"value": fact}))
    return str(written.memory_id)


async def _opened(org: str, ns: str, *hits: Any) -> list[tuple[str, ...]]:
    """The turns the pass opens for the hits of a search that named nobody, each after the
    memory keys the model is shown for it."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.deep_evidence import fetch_raw_evidence

    turns = await fetch_raw_evidence(
        search_input=MemorySearchInput(org=org, namespace=ns, query=QUESTION),
        hits=hits,
        max_chars_per_memory=1000,
        max_chars_total=5000,
        held_out=True,
    )
    return [(*t.memory_keys, t.content) for t in turns]


async def test_an_ask_opens_the_turns_of_the_rows_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.llm.client as llm_client
    from server.core.ch import get_client
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.ask.handler import handle_memory_ask
    from server.memory.app.search.handler import handle_memory_search

    await get_client().connect()
    org, ns = unique_org("deep-rows"), f"deep-rows-{os.urandom(3).hex()}"
    await _remember(org, ns, "alice", "window", 0)
    await _remember(org, ns, "bob", "extracted_from", 20)

    async def both_rows_served() -> bool:
        search = MemorySearchInput(org=org, namespace=ns, query=QUESTION, auto_touch=False)
        found = (await handle_memory_search(search)).results
        return all(any(f'"{fact}"' in h.content_excerpt for h in found) for fact in FACTS.values())

    await eventually(both_rows_served, description="both users' rows searchable")

    async def opened(**who: str) -> set[str]:
        """The users whose turn the model was given."""
        llm = _RecordingLLM()
        monkeypatch.setattr(llm_client, "get_llm_client", lambda: llm)
        out = await handle_memory_ask(
            MemoryAskInput(
                org=org,
                namespace=ns,
                agent="*",
                query=QUESTION,
                depth="raw",
                deep_select="top",
                decompose="off",
                **who,
            )
        )
        assert out.deep_fired and out.deep_keys == [KEY]
        return {user for user, turn in TURNS.items() if any(turn in p for p in llm.prompts)}

    # No token bounds these asks: the request alone names the user.
    assert await opened(user_id="alice") == {"alice"}
    assert await opened(user_id="bob") == {"bob"}
    # Both rows are served, and each opens its own turns: a cited turn of one row does not
    # stand in for the other row's window.
    assert await opened() == {"alice", "bob"}


CITED, WINDOW = ("extracted_from", 20), ("window", 0)


@pytest.mark.parametrize("deleted, current", [(WINDOW, CITED), (CITED, WINDOW)])
async def test_a_memory_written_again_after_its_delete_opens_its_own_turns_alone(
    deleted: tuple[str, int], current: tuple[str, int]
) -> None:
    """The second write draws a new id and the first id's links stay: neither the deleted
    memory's window nor its cited turn is opened beside or instead of the turn of the memory
    as it is. The deleted version is put in an earlier month's partition, where no merge
    meets the new one."""
    from server.core.ch import get_client
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    ch = get_client()
    await ch.connect()
    org, ns = unique_org("deep-again"), f"deep-again-{os.urandom(3).hex()}"
    first = await _remember(org, ns, "alice", *deleted)
    await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=ns, agent="a", user_id="alice", memory_key=KEY)
    )
    await ch.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (created_at - INTERVAL 40 DAY AS created_at) "
        "FROM loom.memory FINAL WHERE org = {org:String} AND memory_id = {id:UUID}",
        {"org": org, "id": first},
    )
    moved = "I left for Porto last week, close to the bridge"
    second = await _remember(
        org, ns, "alice", *current, fact="Porto is where alice lives now", turn=moved
    )
    assert second != first
    hit = SimpleNamespace(memory_key=KEY, _row_identity=("a", "alice", "-"))
    assert await _opened(org, ns, hit) == [(KEY, moved)]
    # A record opens the memory it cites, the deleted one too, beside a record of the other.
    cites = [
        SimpleNamespace(memory_key=key, _record_parent=(memory_id, "a", "alice", "-"))
        for key, memory_id in (("before", first), ("after", second))
    ]
    opened = await _opened(org, ns, *cites)
    assert sorted(opened) == [("after", moved), ("before", TURNS["alice"])]


async def test_a_turn_carries_its_memorys_own_key_only_where_a_hit_names_that_memory() -> None:
    """Two records cite `alice`'s memory. Its key is `bob`'s too, so a hit on his row does not
    put her turn under it; a hit on hers does, beside the keys of both records."""
    from server.core.ch import get_client

    await get_client().connect()
    org, ns = unique_org("deep-keys"), f"deep-keys-{os.urandom(3).hex()}"
    ids = {user: await _remember(org, ns, user, *CITED) for user in TURNS}
    cites = [
        SimpleNamespace(memory_key=key, _record_parent=(ids["alice"], "a", "alice", "-"))
        for key in ("lease", "rent")
    ]
    rows = {user: SimpleNamespace(memory_key=KEY, _row_identity=("a", user, "-")) for user in TURNS}
    assert sorted(await _opened(org, ns, *cites, rows["bob"])) == [
        ("lease", "rent", TURNS["alice"]),
        (KEY, TURNS["bob"]),
    ]
    assert await _opened(org, ns, *cites, rows["alice"]) == [(KEY, "lease", "rent", TURNS["alice"])]


async def test_a_record_opens_no_turn_of_a_memory_its_reader_may_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The newest version of the cited memory carries a removal that lapsed for the reader,
    so no search serves it; `memory.record.write` takes its id under any key."""
    from server.core import label_scope
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    org, ns = unique_org("deep-label"), f"deep-label-{os.urandom(3).hex()}"
    entry = "finance#0:default_label"
    cited = await _remember(org, ns, "bob", *CITED)
    await ch.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed)"
        " FROM loom.memory FINAL WHERE org = {org:String} AND memory_id = {id:UUID}",
        {"org": org, "id": cited, "entry": entry},
    )
    record = SimpleNamespace(memory_key="lease", _record_parent=(cited, "a", "bob", "-"))
    assert await _opened(org, ns, record) == [("lease", TURNS["bob"])]

    async def not_held(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={ns: (entry,)})

    monkeypatch.setattr(label_scope, "_loader", not_held)
    assert await _opened(org, ns, record) == []


@pytest.mark.parametrize("cites", ["", "alice", "flat"])
async def test_a_typed_record_opens_the_turns_of_its_own_memory(cites: str) -> None:
    """`bob`'s record under the shared key opens his turns, or those of the memory it cites,
    another user's of that key or his own under another key, though the search named no user.
    They carry the record's key."""
    from server.core.ch import get_client
    from server.memory.api.models_records import (
        MemoryRecordWriteInput,
        MemorySchemaRegisterInput,
        RecordFieldInput,
        SchemaFieldInput,
    )
    from server.memory.app.records import (
        handle_memory_record_write,
        handle_memory_schema_register,
    )
    from server.memory.app.retrieval.side_legs import _search_memory_records
    from server.memory.app.search.vector_legs import _stamp_row_fields
    from server.memory.domain.search_types import SearchQuery

    await get_client().connect()
    org, ns = unique_org("deep-record"), f"deep-record-{os.urandom(3).hex()}"
    turns = {**TURNS, "flat": "The flat I rent is on the third floor"}
    ids = {user: await _remember(org, ns, user, *CITED) for user in TURNS}
    ids["flat"] = await _remember(
        org, ns, "bob", *CITED, fact="Rents on floor three", turn=turns["flat"], key="home/flat"
    )
    await handle_memory_schema_register(
        MemorySchemaRegisterInput(
            org=org,
            namespace=ns,
            name="home",
            fields=[SchemaFieldInput(name="city", type="string", required=True)],
            created_by="a",
        )
    )
    await handle_memory_record_write(
        MemoryRecordWriteInput(
            org=org,
            namespace=ns,
            schema_name="home",
            memory_key=KEY,
            memory_id=ids.get(cites),
            agent="a",
            user_id="bob",
            fields={"city": RecordFieldInput(value="Oslo")},
        )
    )
    search = SearchQuery(
        org=org,
        namespace=ns,
        scope="private",
        agent="*",
        embedding_model="",
        query_vec=[],
        top_k=5,
        query_text="home city Oslo",
    )
    [record] = await _search_memory_records(get_client(), search)
    hit = _stamp_row_fields(record, SimpleNamespace(memory_key=record.memory_key))
    assert await _opened(org, ns, hit) == [(KEY, turns[cites or "bob"])]
