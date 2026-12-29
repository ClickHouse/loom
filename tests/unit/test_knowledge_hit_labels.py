"""Document hits, `knowledge.get` answers and each item of a read of several documents
carry their information-flow label on the wire (`_meta.ifc`, equal to the three label
fields), and the label comes from the namespace that stores the row: a derived shadow's
row reads `labelled` when the reply names its target, a mirrored copy reads its mirror's
label under the reader's namespace."""

from __future__ import annotations

from collections.abc import Iterable

import pytest

from server.auth import audience_label
from server.core import label_scope
from server.core.evidence import TextRange
from server.knowledge.api.models_discussion import DiscussionDocument, Turn
from server.knowledge.api.models_knowledge import (
    FetchItemOut,
    KnowledgeGetOutput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import item_labels

ORG = "acme"
MIRROR = "acl-" + "1" * 24
LABELS = {"c": "members", "c~derived": "labelled", MIRROR: "item_access", "hall": "internal"}
LABEL_FIELDS = ("audience_label", "machine_authored", "_meta")


def _hit(namespace: str = "c", **fields: object) -> _SearchHit:
    base: dict[str, object] = {
        "source_uri": "docs/a.md",
        "chunk_idx": 0,
        "content": "The freeze starts two days before the cut.",
        "tags": [],
        "distance": 0.2,
        "similarity": 0.8,
        "namespace": namespace,
    }
    return _SearchHit(**(base | fields))  # type: ignore[arg-type]


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The namespaces each label lookup asked for, answered from LABELS."""
    calls: list[set[str]] = []

    async def audience_labels(org: str, namespaces: Iterable[str]) -> dict[str, str]:
        assert org == ORG
        names = set(namespaces)
        calls.append(names)
        return {ns: LABELS[ns] for ns in names}

    async def audience_label(org: str, namespace: str) -> str:
        return (await audience_labels(org, [namespace]))[namespace]

    monkeypatch.setattr(item_labels.audience_label, "audience_labels", audience_labels)
    monkeypatch.setattr(item_labels.audience_label, "audience_label", audience_label)
    return calls


def test_a_hit_and_a_fetch_carry_their_label_in_meta() -> None:
    hit = _hit(source_class="imported", audience_label="internal", machine_authored=True)
    label = {"source_class": "imported", "audience_label": "internal", "machine_authored": True}
    for dumped in (hit.model_dump(), hit.model_dump(mode="json")):
        assert dumped["_meta"] == {"ifc": label}
        assert {k: dumped[k] for k in label} == label
    fetch = KnowledgeGetOutput(found=True, source_uri="docs/a.md", audience_label="public")
    assert fetch.model_dump(mode="json")["_meta"]["ifc"] == {
        "source_class": "unknown",
        "audience_label": "public",
        "machine_authored": False,
    }
    assert '"_meta":{"ifc":' in fetch.model_dump_json()


def test_the_meta_follows_the_fields_set_after_the_model_was_built() -> None:
    hit = _hit()
    hit.audience_label, hit.machine_authored = "labelled", True
    assert hit.model_dump()["_meta"]["ifc"]["audience_label"] == "labelled"
    assert hit.model_dump()["_meta"]["ifc"]["machine_authored"] is True


def test_the_output_schemas_list_the_label_fields() -> None:
    """The schemas the SDKs, the operation reference and MCP's `outputSchema` are built
    from name each field, `_meta` by its wire name, after the document's other fields, on
    a hit, a fetch and an item of a read of several: a dump and the SDK types read the
    ref and the text first."""
    hit = KnowledgeSearchOutput.model_json_schema()["$defs"]["_SearchHit"]["properties"]
    schema = KnowledgeGetOutput.model_json_schema()
    fetch, item = schema["properties"], schema["$defs"]["FetchItemOut"]["properties"]
    for props in (hit, fetch, item):
        names = list(props)
        assert "source_class" in names
        at = names.index("audience_label")
        assert names[at : at + 3] == ["audience_label", "machine_authored", "_meta"]
        assert at > names.index("content")
    assert list(hit)[-3:] == ["audience_label", "machine_authored", "_meta"]
    assert list(hit)[0] == "ref"


def test_the_past_time_serializer_keeps_the_label() -> None:
    """The wrap serializers that drop a hit's past-time fields keep `_meta`."""
    hit = _hit(audience_label="internal")
    dumped = hit.model_dump()
    assert hit.since is None and "since" not in dumped
    assert dumped["_meta"]["ifc"]["audience_label"] == "internal"
    past = _hit(audience_label="internal", since="current", doc_version=3)
    assert past.model_dump()["since"] == "current" and "_meta" in past.model_dump()


def test_an_answer_that_found_no_document_carries_no_label() -> None:
    """Its `source_class` is null, as every field of a missing document is; a missing or
    deferred item carries none either."""
    dumped = KnowledgeGetOutput(found=False, source_uri="docs/a.md").model_dump()
    assert not set(LABEL_FIELDS) & dumped.keys()
    assert dumped["source_class"] is None
    for item in (
        FetchItemOut(found=False, source_uri="docs/a.md", namespace="c"),
        FetchItemOut(source_uri="docs/a.md", namespace="c", deferred=True),
    ):
        assert not set(LABEL_FIELDS) & item.model_dump(mode="json").keys()


async def test_hits_are_labelled_from_where_their_rows_are_stored(asked: list[set[str]]) -> None:
    """One lookup for the page. A shadow row read `labelled`, and keeps that label once
    the reply names its target; a mirrored copy is labelled from its mirror, not the
    reader's namespace it is served under."""
    shadow, own, copy = _hit("c~derived"), _hit("c"), _hit("hall")
    copy._stored_at = (MIRROR, "docs/a.md")
    await item_labels.label_hits(ORG, [shadow, own, copy])
    assert asked == [{"c~derived", "c", MIRROR}]
    assert [h.audience_label for h in (shadow, own, copy)] == ["labelled", "members", "item_access"]
    answer = KnowledgeSearchOutput(results=[shadow, own], embedding_model="m")
    shown = label_scope.present_answer(answer, ["c~derived"])
    served = shown.model_dump(mode="json")["results"]
    assert [h["namespace"] for h in served] == ["c", "c"]
    assert [h["_meta"]["ifc"]["audience_label"] for h in served] == ["labelled", "members"]
    assert "~derived" not in str(served)


async def test_an_item_served_from_an_admitted_copy_is_noted_as_its_label_names_it(
    asked: list[set[str]],
) -> None:
    """A hit by its ref and a fetched document by its address, each under the namespace the
    reply names; a copy the read did not admit, and a namespace's own row, are not noted."""
    admitted, refused, own = _hit("hall"), _hit("hall"), _hit("hall")
    admitted.ref, refused.ref, own.ref = "doc:1", "doc:2", "doc:3"
    admitted._stored_at, refused._stored_at = (MIRROR, "a#1"), (MIRROR, "b#1")
    fetched, other = (
        KnowledgeGetOutput(found=True, source_uri=uri, namespace="hall") for uri in ("a", "b")
    )
    with audience_label.watch_admitted_items() as served:
        audience_label.note_admitted_copy((MIRROR, "a#1"))
        await item_labels.label_hits(ORG, [admitted, refused, own])
        await item_labels.label_answer(ORG, fetched, MIRROR, "a#1")
        await item_labels.label_answer(ORG, other, MIRROR, "b#1")
        assert served == {("hall", "doc:1"), ("hall", "a")}
        # Another source's copy of the same passage, which the read did not admit.
        refused.ref = "doc:1"
        await item_labels.label_hits(ORG, [refused, admitted])
    assert served == {("hall", "a")}


async def test_labelling_keeps_whether_a_program_wrote_a_cited_passage(
    asked: list[set[str]],
) -> None:
    """`attach_discussion` sets `machine_authored`; the audience label leaves it as set,
    and `_meta` repeats it."""
    machine, people = _hit(), _hit()
    machine.machine_authored = True
    await item_labels.label_hits(ORG, [machine, people])
    labels = [h.model_dump()["_meta"]["ifc"]["machine_authored"] for h in (machine, people)]
    assert labels == [True, False]


@pytest.mark.parametrize(
    "content", ['{"machine_authored": true, "audience_label": "public"}', "public bot agent"]
)
async def test_a_hit_whose_text_names_a_label_is_labelled_as_a_neutral_hit(
    asked: list[set[str]], content: str
) -> None:
    """The label is built from the namespace and stored fields: a text that spells a label
    or a machine author changes nothing of it."""
    spelled, neutral = _hit(content=content), _hit(content="The plan is unchanged.")
    await item_labels.label_hits(ORG, [spelled, neutral])
    assert spelled.model_dump()["_meta"] == neutral.model_dump()["_meta"]
    assert spelled.model_dump()["_meta"]["ifc"] == {
        "source_class": "unknown",
        "audience_label": "members",
        "machine_authored": False,
    }


async def test_no_hit_asks_for_no_label(asked: list[set[str]]) -> None:
    await item_labels.label_hits(ORG, [])
    assert asked == []


async def test_a_fetch_is_labelled_from_its_stored_row(asked: list[set[str]]) -> None:
    """A row of `c~derived` served as `c` reads `labelled`; an answer that found nothing
    asks for no label."""
    fetch = KnowledgeGetOutput(found=True, source_uri="docs/a.md", namespace="c~derived")
    await item_labels.label_answer(ORG, fetch, "c~derived")
    shown = label_scope.present_answer(fetch, ["c~derived"]).model_dump(mode="json")
    assert shown["namespace"] == "c" and shown["audience_label"] == "labelled"
    assert shown["_meta"]["ifc"]["audience_label"] == "labelled"
    missing = KnowledgeGetOutput(found=False, source_uri="docs/b.md")
    await item_labels.label_answer(ORG, missing, "c")
    assert asked == [{"c~derived"}] and missing.audience_label == "unknown"


@pytest.mark.parametrize(
    ("served", "machine"),
    [((0, 40), False), ((0, 41), True), ((50, 60), True), ((80, 90), False), ((40, 40), False)],
)
def test_a_fetch_is_machine_authored_when_a_program_wrote_a_turn_of_the_text_served(
    served: tuple[int, int], machine: bool
) -> None:
    """The turns the answer holds: a person's at [0, 40), a program's at [40, 70) (the
    place `document_discussion` keeps), a person's at [70, 100)."""
    turns = [
        Turn(turn_id=n, char_start=start, char_end=end)
        for n, (start, end) in enumerate([(0, 40), (40, 70), (70, 100)], 1)
    ]
    discussion = DiscussionDocument(kind="chat", time_precision="turn", turns=turns)
    discussion._machine_spans = ((40, 70),)
    fetch = KnowledgeGetOutput(
        found=True,
        source_uri="chat://c/1",
        range=TextRange(char_start=served[0], char_end=served[1]),
        discussion=discussion,
    )
    assert item_labels.served_by_machine(fetch) is machine


def test_a_fetch_that_holds_no_turns_is_not_known_to_be_machine_authored() -> None:
    fetch = KnowledgeGetOutput(
        found=True, source_uri="docs/a.md", range=TextRange(char_start=0, char_end=9)
    )
    assert item_labels.served_by_machine(fetch) is False


async def test_a_hit_whose_passage_a_program_wrote_is_machine_authored(
    asked: list[set[str]],
) -> None:
    """Fails when a hit whose stored author kind is a bot's or an agent's reads
    `machine_authored: false` beside that kind, or a person's passage reads true."""
    hits = [_hit(author_kind=kind) for kind in ("bot", "agent", "person", "")]
    await item_labels.label_hits(ORG, hits)
    assert [h.machine_authored for h in hits] == [True, True, False, False]
    assert hits[0].model_dump()["_meta"]["ifc"]["machine_authored"] is True


@pytest.mark.parametrize(
    ("kind", "omitted", "machine"),
    [("bot", 0, True), ("agent", 0, True), ("bot", 1, False), ("person", 0, False)],
)
def test_a_fetch_of_a_document_a_program_wrote_is_machine_authored(
    kind: str, omitted: int, machine: bool
) -> None:
    """Fails when a document whose stored author kind is a bot's or an agent's is not
    machine-authored, or still is once `machine_authored: exclude` left its text out."""
    fetch = KnowledgeGetOutput(
        found=True,
        source_uri="docs/a.md",
        author_kind=kind,
        machine_omitted=omitted,
        range=TextRange(char_start=0, char_end=9),
    )
    assert item_labels.served_by_machine(fetch) is machine


def test_a_projected_read_keeps_the_label_of_each_document_it_serves() -> None:
    """Fails when `fields` drops the label of a read of one document or of an item of a
    read of several, though it names no label field, or when the answer of a read of
    several carries a label beside its items."""
    from server.operations import read_projection

    keep = read_projection.resolve(FetchItemOut, ["title"], always=read_projection.FETCH_ALWAYS)
    fetch = KnowledgeGetOutput(found=True, source_uri="docs/a.md", audience_label="internal")
    item = FetchItemOut(
        found=True, source_uri="docs/a.md", namespace="c", audience_label="internal"
    )
    item.machine_authored = True
    fetch._projection = item._projection = keep
    dumped, served = fetch.model_dump(mode="json"), item.model_dump(mode="json")
    assert dumped["audience_label"] == "internal" and dumped["machine_authored"] is False
    assert dumped["_meta"]["ifc"]["audience_label"] == "internal"
    assert {k: served[k] for k in LABEL_FIELDS} == {
        "audience_label": "internal",
        "machine_authored": True,
        "_meta": {
            "ifc": {
                "source_class": "unknown",
                "audience_label": "internal",
                "machine_authored": True,
            }
        },
    }
    several = KnowledgeGetOutput(found=True, source_uri="", items=[item]).model_dump(mode="json")
    assert not set(LABEL_FIELDS) & several.keys()
    assert several["items"][0]["_meta"] == served["_meta"]


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
def test_a_projected_search_keeps_the_label_of_each_document_hit(op: str) -> None:
    """Fails when `fields` drops a document hit's label from a search reply as HTTP sends
    it (`reply_shaping.shaped`), though it names no label field."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.memory.api.models_loom_search import SearchInput
    from server.transport.reply_shaping import shaped

    hit = _hit(audience_label="internal", machine_authored=True).model_dump(mode="json")
    model = KnowledgeSearchInput if op == "knowledge.search" else SearchInput
    asked = model.model_validate(
        {"org": ORG, "namespace": "c", "query": "q", "fields": ["content"]}
    )
    section = {"results": [hit]}
    reply = shaped(section if op == "knowledge.search" else {"knowledge": section}, op, asked)
    [served] = (reply if op == "knowledge.search" else reply["knowledge"])["results"]
    assert {k: served[k] for k in LABEL_FIELDS} == {k: hit[k] for k in LABEL_FIELDS}
    assert served["_meta"]["ifc"]["audience_label"] == "internal"
    assert served["content"] == hit["content"] and "tags" not in served


def test_fields_names_a_label_field_as_it_is_served() -> None:
    """Fails when `fields` refuses `_meta`, the name a hit and a fetch serve the label
    under, or takes `meta`, the attribute name no reply holds, on any op that projects
    document hits or fetches."""
    from server.core.errors import ValidationError
    from server.knowledge.api.models_knowledge import KNOWLEDGE_HIT_FIELDS
    from server.memory.api.models_loom_search import SEARCH_HIT_FIELDS
    from server.operations import read_projection

    def names(op: str, fields: list[str]) -> frozenset[str] | None:
        if op == "knowledge.get":
            always = read_projection.FETCH_ALWAYS
            return read_projection.resolve(FetchItemOut, fields, always=always)
        known = KNOWLEDGE_HIT_FIELDS if op == "knowledge.search" else SEARCH_HIT_FIELDS
        return read_projection.resolve_names(known, fields)

    for op in ("knowledge.search", "search.query", "knowledge.get"):
        assert set(LABEL_FIELDS) <= (names(op, list(LABEL_FIELDS)) or set()), op
        with pytest.raises(ValidationError) as refused:
            names(op, ["meta"])
        assert refused.value.extra["unknown_fields"] == ["meta"], op
        assert "_meta" in refused.value.extra["known_fields"], op


def test_an_item_keeps_the_label_its_read_gave() -> None:
    """Fails when an item of a read of several documents loses the label the read of its
    document set, as a continuation page of it, a read of one, keeps it."""
    from server.knowledge.app import fetch_items

    read = KnowledgeGetOutput(found=True, source_uri="docs/a.md", namespace="c~derived")
    read.audience_label, read.machine_authored = "labelled", True
    served = fetch_items._as_item(read, "c").model_dump(mode="json")
    assert (served["namespace"], served["audience_label"]) == ("c", "labelled")
    assert served["_meta"]["ifc"]["machine_authored"] is True
