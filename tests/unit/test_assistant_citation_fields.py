"""A verified citation carries the display and evidence fields of the item of the read it
matched, copied from that item alone: a document read that carried no title, link or date
is completed from its live row in one read per answer, inside the answer's namespace. An
unverified citation carries none of them."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.assistant.api.models import AssistantAskOutput, AssistantCitation
from server.assistant.app import citation_rows, evidence, runtime
from server.assistant.app.tools import Receipt
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.citation_fields import (
    CITATION_TAGS_MAX,
    SNIPPET_CHARS,
    display_date,
)
from server.auth import reach
from server.core.field_classes import MASKED, Declaration, Held
from server.insights.app import doc_sets
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.app import field_masking, hit_documents
from server.observability import degradations
from tests.unit import _decision_reads as decision_reads
from tests.unit._assistant_script import Turn, citations_of, run_answer
from tests.unit._field_class_world import (
    classed_world,
    parties_world,
    requests_with_another_party,
)
from tests.unit.principals import acting_as, principal

HOME = "acme-handbook"
MODIFIED, CREATED, SYNCED = (
    "2026-03-02T09:30:00+00:00",
    "2025-11-20T14:00:00+00:00",
    "2026-03-04T06:00:00+00:00",
)
LOCATOR = {"page": 3, "authors": [{"name": "Handbook Editor"}], "authors_total": 1}
HIT = {
    "source_uri": "handbook/deploys.md",
    "chunk_idx": 2,
    "content": "Deploys freeze from Friday noon until Monday morning.",
    "tags": ["deploys", "policy"],
    "namespace": "",
    "section": "Deploys > Freeze",
    "title": "Deploy handbook",
    "source_link": "https://wiki.example.com/handbook/deploys",
    "source_modified_at": MODIFIED,
    "created_at": CREATED,
    "authority": "authoritative",
    "evidence": "discovery",
    "matched_by": ["words"],
    "locator": LOCATOR,
    "synced_from": {"name": "team-wiki", "kind": "wiki", "document_id": "p-1", "synced_at": SYNCED},
    "use_guidance": {"lifecycle": {"status": "current"}},
}
CITED = "[doc:handbook/deploys.md § Deploys > Freeze]"
EVERY_FIELD = {
    "title": "Deploy handbook",
    "link": "https://wiki.example.com/handbook/deploys",
    "date": MODIFIED,
    "date_kind": "modified",
    "modified_at": MODIFIED,
    "created_at": CREATED,
    "synced_at": SYNCED,
    "status": "current",
    "authority": "authoritative",
    "complete": False,
    "origin": LOCATOR,
    "namespace": HOME,
    "source": "team-wiki",
    "source_kind": "wiki",
    # A discussion's fields, empty on a document that is none.
    "discussion": "",
    "topic": "",
    "tags": ["deploys", "policy"],
    "snippet": "Deploys freeze from Friday noon until Monday morning.",
    "sql_digest": "",
    "doc_sets": [],
    # A live call's fields, empty on every other kind.
    "operation": "",
    "operation_title": "",
    "parameter_digest": "",
    "fetched_at": None,
    "row_count": None,
    "decision": None,
}
# Every field a verified citation may carry beyond the check itself, as an unread one has
# it. A quote is the answer's own, verified or not.
EMPTY = {
    name: field.get_default(call_default_factory=True)
    for name, field in AssistantCitation.model_fields.items()
    if name not in {"kind", "text", "verified", "reason", "ref", "anchor", "quote"}
}


def _receipt(op: str, result: dict[str, Any], **arguments: Any) -> Receipt:
    return Receipt(op, {"org": "acme", "namespace": HOME, **arguments}, result, "model_tool", 1)


def _search(*hits: dict[str, Any]) -> Receipt:
    return _receipt("knowledge.search", {"results": list(hits)}, query="deploy freeze")


def _grep(*lines: tuple[str, str]) -> Receipt:
    rows = [{"namespace": ns, "source_uri": uri, "line": 4, "text": "freeze"} for ns, uri in lines]
    return _receipt("knowledge.grep", {"lines": rows, "truncated": False}, pattern="freeze")


def _row(uri: str, namespace: str = HOME, **fields: Any) -> dict[str, Any]:
    """A live document row as `hit_documents.page_rows` answers it."""
    metadata = {"source_created_at": CREATED, "source_modified_at": MODIFIED}
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": f"Title of {uri}",
        "source_link": f"https://wiki.example.com/{uri}",
        "source_modified_at": MODIFIED,
        "metadata": json.dumps(metadata),
        "tags": ["handbook"],
        **fields,
    }


class Reads:
    """The row read the citations' completion makes, recorded and answered as set."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.failure: Exception | None = None
        self.row_reads: list[list[tuple[str, str]]] = []

    async def page_rows(self, org: str, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        assert org == "acme"
        self.row_reads.append(list(keys))
        if self.failure:
            raise self.failure
        return [r for r in self.rows if (r["namespace"], r["source_uri"]) in keys]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    reads = Reads()
    monkeypatch.setattr(hit_documents, "page_rows", reads.page_rows)
    return reads


def _checked(
    text: str, receipts: list[Receipt], members: tuple[str, ...] = (HOME,)
) -> tuple[list[AssistantCitation], list[str]]:
    """The citations of `text` as an answer over `members` ends them: verified against
    `receipts`, then completed; and the degradations the completion noted."""

    async def run() -> tuple[list[AssistantCitation], list[str]]:
        cited = citations_of(text, receipts)
        await citation_rows.fill("acme", members, cited)
        return cited, degradations.current()

    return asyncio.run(run())


def _shown(citation: AssistantCitation) -> dict[str, Any]:
    return {k: v for k, v in citation.model_dump().items() if k in EMPTY}


def test_a_search_hit_fills_every_field_of_its_citation(reads: Reads) -> None:
    (cited,), _ = _checked(CITED, [_search(HIT)])
    assert cited.verified and _shown(cited) == EVERY_FIELD
    assert reads.row_reads == []


def test_the_stream_the_whole_answer_and_the_op_carry_the_same_citation(
    monkeypatch: pytest.MonkeyPatch, reads: Reads
) -> None:
    def tools_answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        return {"results": [HIT] if name == "loom_knowledge_search" else []}

    def answered(*, progress: bool) -> tuple[Any, list[Any]]:
        text = f"Deploys freeze on Fridays {CITED}."
        return run_answer(
            monkeypatch,
            "When do deploys freeze?",
            turns=[Turn(text)],
            tools_answer=tools_answer,
            progress=progress,
        )

    _, events = answered(progress=True)
    (streamed,) = next(
        e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"
    )["citations"]
    whole, _ = answered(progress=False)
    output = AssistantAskOutput(citations=whole.citations).model_dump(mode="json")
    assert output["citations"] == [streamed] == [c.model_dump() for c in whole.citations]
    assert streamed["verified"] and {k: streamed[k] for k in EVERY_FIELD} == EVERY_FIELD


def test_a_document_with_no_link_cites_an_empty_one_and_still_supports_the_answer(
    reads: Reads,
) -> None:
    reads.rows = [_row("handbook/oncall.md", source_link="", title="")]
    hit = {**HIT, "source_link": None}
    text = f"Deploys freeze on Fridays {CITED}; the rota is posted [doc:handbook/oncall.md]."
    receipts = [_search(hit), _grep((HOME, "handbook/oncall.md"))]
    cited, _ = _checked(text, receipts)
    assert [(c.verified, c.link) for c in cited] == [(True, ""), (True, "")]
    assert evidence.support(text, receipts, cited) == "supported"


def test_a_copy_names_the_source_that_wrote_it_and_when_that_source_confirmed_it(
    reads: Reads,
) -> None:
    (cited,), _ = _checked(CITED, [_search(HIT)])
    assert (cited.source, cited.source_kind, cited.synced_at) == ("team-wiki", "wiki", SYNCED)


def test_grep_citations_of_two_documents_read_their_rows_once(reads: Reads) -> None:
    deploys, oncall = "handbook/deploys.md", "handbook/oncall.md"
    reads.rows = [_row(deploys), _row(oncall)]
    text = f"See [doc:{deploys}], [doc:{oncall}] and again [doc: {deploys}]."
    cited, _ = _checked(text, [_grep((HOME, deploys), (HOME, oncall))])
    assert reads.row_reads == [[(HOME, deploys), (HOME, oncall)]]
    assert [c.verified for c in cited] == [True, True, True]
    for c, uri in zip(cited, [deploys, oncall, deploys], strict=True):
        assert (c.title, c.link) == (f"Title of {uri}", f"https://wiki.example.com/{uri}")
        assert (c.modified_at, c.created_at, c.tags) == (MODIFIED, CREATED, ["handbook"])
        assert (c.date, c.date_kind) == (MODIFIED, "modified")
        assert (c.snippet, c.namespace) == ("freeze", HOME)


def test_a_read_that_carried_a_title_reads_no_row(reads: Reads) -> None:
    got = {"found": True, "source_uri": "handbook/deploys.md", "title": "Deploy handbook"}
    (cited,), _ = _checked("[doc:handbook/deploys.md]", [_receipt("knowledge.get", got)])
    assert cited.verified and cited.title == "Deploy handbook"
    assert reads.row_reads == []


def test_an_unreadable_row_leaves_the_fields_empty_and_the_citation_verified(
    reads: Reads,
) -> None:
    reads.failure = ConnectionError("no route to the store")
    (cited,), noted = _checked("[doc:handbook/oncall.md]", [_grep((HOME, "handbook/oncall.md"))])
    assert cited.verified and (cited.title, cited.link, cited.date) == ("", "", "")
    assert noted == ["assistant: citation_rows_unread (ConnectionError)"]


# A namespace that declares a field class, a document of it whose title and one tag hold
# a value of the class, and a citation of that document a grep line verified, which
# carries no title: its live row completes it.
CLASSED = [Declaration("a", "customer", "customer_id", "facet:plans/customer")]
CLASSED_URI = "doc://made-up/one"


def _classed_row() -> dict[str, Any]:
    return _row(CLASSED_URI, namespace="a", title="Call with ACME-7", tags=["plans", "ACME-7"])


def _untitled_hit(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    """A search whose one hit names the classed document and carries no title, link or
    date, so its citation is completed from the live row."""
    hit = {"source_uri": CLASSED_URI, "chunk_idx": 0, "content": "freeze", "namespace": "a"}
    return {"results": [hit] if name == "loom_knowledge_search" else []}


def test_a_citation_completed_from_its_live_row_masks_the_title(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a citation completed from its live row carries, in its title or a tag,
    a value of a field class the request does not read; when a request that reads the
    class gets it masked; or when field classes that cannot be read fail the answer or
    take away what the citation's own read gave it."""
    world = classed_world(monkeypatch, CLASSED)
    world.value(CLASSED_URI, "ACME-7", ns="a")
    reads.rows = [_classed_row()]
    text, receipts = f"[doc:{CLASSED_URI}]", [_grep(("a", CLASSED_URI))]

    (cited,), noted = _checked(text, receipts, ("a",))
    assert cited.verified and cited.title == f"Call with {MASKED}"
    assert (cited.tags, cited.link) == (
        ["plans", MASKED],
        f"https://wiki.example.com/{CLASSED_URI}",
    )
    assert noted == [] and world.counted == [("customer_id", "search", 2)]

    world.held["a"] = Held(False, frozenset({"customer_id"}))
    (cited,), _ = _checked(text, receipts, ("a",))
    assert (cited.title, cited.tags) == ("Call with ACME-7", ["plans", "ACME-7"])

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    (cited,), noted = _checked(text, receipts, ("a",))
    assert cited.verified and (cited.title, cited.tags, cited.link) == ("", [], "")
    assert (cited.snippet, cited.namespace) == ("freeze", "a")
    assert noted == ["assistant: citation_rows_unread (field_classes_unavailable)"]


def test_a_citations_title_is_masked_by_the_classes_every_party_of_the_request_reads(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the title a citation takes from its live row is served whole to a
    request one of whose parties does not read its field class (an audience, the bot
    behind an agent, the bot a person's call runs through, a trusted caller that carries
    the call), inside the op's bound reach or in an answer that streams once its route's
    reach block ended; or when the asker alone, who reads the class, gets it masked."""
    parties_world(monkeypatch, CLASSED)

    async def item_values(org: str, items: Any, pairs: Any, **_: Any) -> list[Any]:
        return [field_masking.store.ItemValue("a", CLASSED_URI, "customer", "ACME-7", "keyword")]

    monkeypatch.setattr(field_masking.store, "item_values", item_values)
    reads.rows = [_classed_row()]
    text, receipts = f"[doc:{CLASSED_URI}]", [_grep(("a", CLASSED_URI))]
    alone = principal("admin", org="acme", namespaces=("a",), subject="ci", service_account=False)
    with acting_as(alone):
        (cited,), _ = _checked(text, receipts, ("a",))
    assert cited.title == "Call with ACME-7"

    requests = asyncio.run(
        requests_with_another_party(monkeypatch, "assistant.ask", org="acme", namespace="a")
    )
    assert len(requests) == 5
    masked = (f"Call with {MASKED}", ["plans", MASKED], [])
    for auth, bound in requests:
        with acting_as(auth), reach.bound(bound, metered=False):
            (cited,), noted = _checked(text, receipts, ("a",))
        assert (cited.title, cited.tags, noted) == masked
        # Once the block that bound the reach ended, the answer's ticket alone holds it.
        ticket = SimpleNamespace(answer_reach=bound)
        with acting_as(auth), runtime._reach_again(ticket):  # type: ignore[arg-type]
            (cited,), noted = _checked(text, receipts, ("a",))
        assert (cited.title, cited.tags, noted) == masked

    # The stream of an agent's answer, whose bot the reach alone names.
    agent, bound = requests[1]
    assert (agent.subject, bound.bot, reach.current()) == ("sa:helper:triage", "helper", None)
    with acting_as(agent):
        answer, _ = run_answer(
            monkeypatch,
            "When do deploys freeze?",
            turns=[Turn(calls=[("loom_knowledge_search", {"query": "freeze"})]), Turn(text)],
            tools_answer=_untitled_hit,
            answer_set=AnswerSet("a", ("a",)),
            answer_reach=bound,
        )
    assert [(c.verified, c.title) for c in answer.citations] == [(True, f"Call with {MASKED}")]


def test_the_date_shown_is_the_modified_one_else_the_created_one(reads: Reads) -> None:
    assert display_date(MODIFIED, CREATED) == (MODIFIED, "modified")
    assert display_date("", CREATED) == (CREATED, "created")
    assert display_date("", "") == ("", "")
    (cited,), _ = _checked(CITED, [_search({**HIT, "source_modified_at": None})])
    assert (cited.date, cited.date_kind) == (CREATED, "created")


def test_a_live_row_with_only_a_created_date_shows_it(reads: Reads) -> None:
    reads.rows = [_row("handbook/oncall.md", source_modified_at=None)]
    (cited,), _ = _checked("[doc:handbook/oncall.md]", [_grep((HOME, "handbook/oncall.md"))])
    assert (cited.modified_at, cited.date, cited.date_kind) == ("", CREATED, "created")


CHAT_HIT = {
    **HIT,
    "source_uri": "chat/design/2026-03-03",
    "section": "",
    "discussion": {"kind": "chat", "topic": "#design", "time_precision": "turn"},
}


def test_a_search_query_chat_hit_cites_a_discussion_and_its_topic(reads: Reads) -> None:
    result = {"knowledge": {"results": [CHAT_HIT]}, "memory": {"results": []}}
    receipt = _receipt("search.query", result, query="design review")
    (cited,), _ = _checked("[doc:chat/design/2026-03-03]", [receipt])
    assert cited.verified and (cited.discussion, cited.topic) == ("chat", "#design")


def test_a_discussion_kind_the_wire_does_not_know_cites_none(reads: Reads) -> None:
    odd = {**CHAT_HIT, "discussion": {"kind": "podcast", "topic": "#design"}}
    (cited,), _ = _checked("[doc:chat/design/2026-03-03]", [_search(odd)])
    assert (cited.discussion, cited.topic) == ("", "#design")


def test_a_live_row_names_its_discussion_from_its_metadata_and_no_topic(reads: Reads) -> None:
    metadata = {"source_kind": "slack", "source_modified_at": MODIFIED}
    reads.rows = [_row("chat/ops/2026-03-03", metadata=json.dumps(metadata))]
    (cited,), _ = _checked("[doc:chat/ops/2026-03-03]", [_grep((HOME, "chat/ops/2026-03-03"))])
    assert (cited.discussion, cited.topic) == ("chat", "")


def test_a_mirrored_chat_line_in_an_answer_that_is_not_mirrored_cites_no_discussion(
    reads: Reads,
) -> None:
    # A mirror's namespace is never in the set of an answer that is not mirrored, so the
    # row that would name the discussion is never read.
    mirror, uri = "acme-mirror", "chat/ops/2026-03-03"
    metadata = {"source_kind": "slack", "source_modified_at": MODIFIED}
    reads.rows = [_row(uri, namespace=mirror, metadata=json.dumps(metadata))]
    (cited,), _ = _checked(f"[doc:{uri}]", [_grep((mirror, uri))])
    assert (cited.discussion, cited.topic) == ("", "") and reads.row_reads == []


def test_tags_and_the_snippet_are_cut_to_their_bounds(reads: Reads) -> None:
    hit = {**HIT, "tags": [f"tag-{i}" for i in range(25)], "content": "x" * 5000}
    (cited,), _ = _checked(CITED, [_search(hit)])
    assert cited.tags == [f"tag-{i}" for i in range(CITATION_TAGS_MAX)]
    assert len(cited.snippet) == SNIPPET_CHARS == 200


def test_a_statement_citation_carries_its_digest(reads: Reads) -> None:
    sql = "SELECT count() FROM memory"
    receipt = _receipt("insights.query", {"rows": [[3]], "sql_digest": "sha256:aa"}, sql=sql)
    (cited,), _ = _checked(f"```sql\n{sql}\n```", [receipt])
    assert cited.verified and cited.sql_digest == "sha256:aa" and cited.doc_sets == []


def test_a_statement_citation_carries_every_filter_of_each_document_set_it_read(
    reads: Reads,
) -> None:
    sql = "SELECT (SELECT count() FROM docs_oom), (SELECT count() FROM docs_slow)"
    sets = {
        "oom": {
            "contains": "out of memory",
            "contains_whole": True,
            "tags": ["incident"],
            "uri_prefix": ["runbooks/"],
            "since": "2026-01-01T09:00:00+09:00",
            "date": "created",
        },
        "slow": {
            "query": "slow page load",
            "match": "all",
            "tags": ["web", "incident"],
            "tags_every": True,
            "sources": ["team-wiki"],
            "kinds": ["wiki"],
        },
    }
    statement = "-- doc_set oom: {...}\n-- doc_set slow: {...}\n" + sql
    result = {
        "rows": [[12]],
        "sql_digest": "sha256:bb",
        "statement": statement,
        # In name order, as the op reports them; the transport leaves out default fields.
        "doc_sets": [
            {"name": "oom", "documents": 10_000, "truncated": True, "cut": {"reason": "cap"}},
            {"name": "slow", "documents": 2, "from_mirrors": 1},
        ],
    }
    receipt = _receipt("insights.query", result, sql=sql, doc_sets=sets)
    (cited,), _ = _checked(f"```sql\n{statement}\n```", [receipt])
    assert cited.verified and cited.sql_digest == "sha256:bb"
    assert [s.model_dump() for s in cited.doc_sets] == [
        {
            "name": "oom",
            "predicate": "out of memory",
            "contains_whole": True,
            "query": "",
            "match": "any",
            "tags": ["incident"],
            "tags_every": False,
            "prefix": ["runbooks/"],
            "sources": [],
            "kinds": [],
            "window": {"since": "2026-01-01T00:00:00+00:00", "until": "", "date": "created"},
            "documents": 10_000,
            "truncated": True,
            "cut": "cap",
        },
        {
            "name": "slow",
            "predicate": "",
            "contains_whole": False,
            "query": "slow page load",
            "match": "all",
            "tags": ["web", "incident"],
            "tags_every": True,
            "prefix": [],
            "sources": ["team-wiki"],
            "kinds": ["wiki"],
            "window": None,
            "documents": 2,
            "truncated": False,
            "cut": "",
        },
    ]


def test_a_statement_citation_reports_each_set_s_filters_as_the_op_applied_them(
    reads: Reads,
) -> None:
    sql = "SELECT count() FROM docs_a"
    sent = {"a": {"tags": ["incident", ""], "uri_prefix": [" runbooks/ ", "runbooks/"]}}
    statement = doc_sets.statement_of(sql, {"a": DocSetSpec.model_validate(sent["a"])})
    line, _ = statement.split("\n")
    assert line == '-- doc_set a: {"tags":["incident"],"uri_prefix":["runbooks/"]}'
    result = {
        "rows": [[3]],
        "sql_digest": "sha256:cc",
        "statement": statement,
        "doc_sets": [{"name": "a", "documents": 3}],
    }
    receipt = _receipt("insights.query", result, sql=sql, doc_sets=sent)
    (cited,), _ = _checked(f"```sql\n{statement}\n```", [receipt])
    (doc_set,) = cited.doc_sets
    assert cited.verified and (doc_set.tags, doc_set.prefix) == (["incident"], ["runbooks/"])


def test_a_row_outside_the_answer_namespace_is_never_read(reads: Reads) -> None:
    reads.rows = [_row("handbook/oncall.md", namespace="other")]
    (cited,), _ = _checked("[doc:handbook/oncall.md]", [_grep(("other", "handbook/oncall.md"))])
    assert cited.verified and cited.namespace == "other" and cited.title == ""
    assert reads.row_reads == []


def test_a_row_of_another_namespace_of_the_answers_set_is_read_where_it_was_found(
    reads: Reads,
) -> None:
    """Each citation is completed from the namespace it was read in, in one read; a
    namespace outside the set is never read."""
    reads.rows = [_row("handbook/oncall.md", namespace="docs-public")]
    text = "[doc:handbook/oncall.md] [doc:handbook/deploys.md]"
    receipts = [_grep(("docs-public", "handbook/oncall.md"), ("other", "handbook/deploys.md"))]
    public, other = _checked(text, receipts, (HOME, "docs-public"))[0]
    assert (public.namespace, public.title) == ("docs-public", "Title of handbook/oncall.md")
    assert (other.namespace, other.title) == ("other", "")
    assert reads.row_reads == [[("docs-public", "handbook/oncall.md")]]


def test_an_unverified_citation_carries_no_field_even_beside_a_verified_one_of_its_document(
    reads: Reads,
) -> None:
    reads.rows = [_row("handbook/oncall.md")]
    text = "[doc:handbook/oncall.md § Missing] [doc:handbook/oncall.md]"
    unread, read = _checked(text, [_grep((HOME, "handbook/oncall.md"))])[0]
    assert not unread.verified and _shown(unread) == EMPTY
    assert read.verified and read.title == "Title of handbook/oncall.md"


def test_a_memory_citation_that_is_no_decision_has_no_title_link_or_decision(
    reads: Reads,
) -> None:
    rows = [{"value": "Deploys freeze on Fridays.", "version": 3, "tags": ["policy"]}]
    receipt = _receipt("memory.history", {"rows": rows}, memory_key="policy/deploys")
    (cited,), _ = _checked("[memory:policy/deploys@v3]", [receipt])
    assert cited.verified and (cited.title, cited.link, cited.decision) == ("", "", None)
    assert (cited.snippet, cited.tags, cited.namespace) == (
        "Deploys freeze on Fridays.",
        ["policy"],
        HOME,
    )
    assert reads.row_reads == []


DECISION_KEY = "decision:0a1b2c"
SAID = "2026-03-04T10:12:34+00:00"
RECORDING = "https://media.example.com/r/planning"
QUOTE = decision_reads.quote(
    text="We ship the rollout on Monday.",
    speaker="Ana Diaz",
    said_at=SAID,
    offset_start_ms=754_000,
    link=RECORDING,
    link_kind="recording",
    time_precision="turn",
)
# A decision row as memory.get serves it: its origin, quote, valid_at and people.
GOT = decision_reads.got(
    version=7,
    value="Ship the rollout on Monday.",
    origin="meeting",
    quote=QUOTE,
    valid_at="2026-03-09T08:00:00Z",
    created_at=CREATED,
    decision_maker="Ana Diaz",
    decision_maker_basis="stated",
    owner="Bo Chen",
    owner_basis="asserted",
)


def test_a_decision_row_read_by_key_cites_its_quote_at_its_offset_said_time_and_people(
    reads: Reads,
) -> None:
    receipt = _receipt("memory.get", GOT, memory_key=DECISION_KEY)
    (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [receipt])
    assert cited.verified and cited.decision is not None
    assert (cited.title, cited.link) == ("", f"{RECORDING}#t=754")
    assert (cited.date, cited.date_kind, cited.created_at) == (SAID, "modified", CREATED)
    assert cited.decision.model_dump() == {
        "origin": "meeting",
        "source_title": "",
        "speaker": "Ana Diaz",
        "said_at": SAID,
        "offset_ms": 754_000,
        "recording_file": 0,
        "decision_maker": "Ana Diaz",
        "decision_maker_basis": "stated",
        "decision_maker_resolved": False,
        "owner": "Bo Chen",
        "owner_basis": "asserted",
        "owner_resolved": False,
        "version": "7",
        "state": "",
        "line": (
            'Decision, meeting, said by "Ana Diaz" on 4 Mar 2026 (at 12:34); '
            'decided by "Ana Diaz"; owner "Bo Chen" (unconfirmed)'
        ),
    }
    # The locator stays the item's own: the decision's origin is `decision.origin`.
    assert cited.origin is None


def test_a_decision_with_no_quote_is_dated_when_it_was_made(reads: Reads) -> None:
    receipt = _receipt("memory.get", {**GOT, "quote": None}, memory_key=DECISION_KEY)
    hit = decision_reads.search_hit(
        memory_key=DECISION_KEY, version=7, origin="meeting", valid_at=SAID
    )
    search = _receipt("memory.search", {"results": [hit]}, query="rollout")
    for read, made in ((receipt, "2026-03-09T08:00:00+00:00"), (search, SAID)):
        (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [read])
        assert cited.decision is not None and cited.decision.said_at == made
        assert (cited.date, cited.date_kind, cited.link) == (made, "modified", "")


# Where GOT's quote was said, as a search.query memory hit serves it: with its source's
# title, without how precisely its time is known.
FOUND = decision_reads.searched(
    quote={
        "source_title": "Weekly planning",
        "speaker": "Ana Diaz",
        "said_at": SAID,
        "offset_start_ms": 754_000,
        "link": RECORDING,
        "link_kind": "recording",
    },
    memory_key=DECISION_KEY,
    version=7,
    origin="meeting",
    valid_at="2026-03-09T08:00:00Z",
)


def _found(*hits: dict[str, Any]) -> Receipt:
    return _receipt("search.query", {"memory": {"results": list(hits)}}, query="rollout")


def test_a_decision_found_by_search_query_cites_its_quote_and_source_title(reads: Reads) -> None:
    (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [_found(FOUND)])
    assert cited.verified and cited.decision is not None
    # The hit states no time precision, so its recording link opens at the start.
    assert (cited.title, cited.link, cited.date) == ("Weekly planning", RECORDING, SAID)
    assert (cited.decision.speaker, cited.decision.offset_ms) == ("Ana Diaz", 754_000)


def test_a_decision_read_after_its_search_hit_cites_the_rows_quote(reads: Reads) -> None:
    hit = decision_reads.search_hit(memory_key=DECISION_KEY, version=7, origin="meeting")
    searched = _receipt("memory.search", {"results": [hit]}, query="rollout")
    got = _receipt("memory.get", GOT, memory_key=DECISION_KEY)
    for first, title in ((_found(FOUND), "Weekly planning"), (searched, "")):
        (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [first, got])
        assert cited.decision is not None and cited.decision.speaker == "Ana Diaz"
        assert (cited.title, cited.link, cited.date) == (title, f"{RECORDING}#t=754", SAID)
        assert (cited.decision.source_title, cited.decision.owner) == (title, "Bo Chen")


# A memory.chain read from the decision: its seed's decision record, and a later decision
# of another namespace of the answer's set that revises it.
CHAINED = decision_reads.chain(
    DECISION_KEY,
    {
        "memory_key": DECISION_KEY,
        "namespace": HOME,
        "version": 7,
        "origin": "meeting",
        "quote": QUOTE,
        "owner": "Bo Chen",
        "owner_basis": "stated",
    },
    edges=[
        {
            "from_key": "decision:9f8e",
            "to_key": DECISION_KEY,
            "relation": "revises",
            "from_namespace": "acme-ops",
        }
    ],
    linked=[("decision:9f8e", "acme-ops")],
)


def test_a_decision_chain_verifies_a_citation_of_its_seeds_version(reads: Reads) -> None:
    receipt = _receipt("memory.chain", CHAINED, memory_key=DECISION_KEY, direction="both")
    (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [receipt])
    assert cited.verified and cited.decision is not None
    assert (cited.namespace, cited.link) == (HOME, f"{RECORDING}#t=754")
    assert (cited.decision.owner, cited.decision.version) == ("Bo Chen", "7")


def test_a_decision_chain_verifies_nothing_but_its_seeds_version(reads: Reads) -> None:
    receipt = _receipt("memory.chain", CHAINED, memory_key=DECISION_KEY, direction="both")
    # A linked node names a key and no version; another version of the seed was not read.
    for text in ("[memory:decision:9f8e@v1]", f"[memory:{DECISION_KEY}@v6]"):
        (cited,), _ = _checked(text, [receipt])
        assert (cited.verified, cited.reason) == (False, "this answer did not read this source")
        assert cited.decision is None
    # A seed that is no decision has no record to match.
    plain = _receipt("memory.chain", decision_reads.chain("note:1"), memory_key="note:1")
    (cited,), _ = _checked("[memory:note:1@v1]", [plain])
    assert not cited.verified


# A memory.history read of the decision: version 6 said in a meeting, superseded by
# version 7. Each row's value is its decision's statement, as a decision row holds it.
HISTORY = decision_reads.history(
    [
        decision_reads.history_row(7, "Ship the rollout on Tuesday."),
        decision_reads.history_row(6, "Ship the rollout on Monday."),
    ],
    [
        decision_reads.decision_version(
            version_id="r6",
            said_at="2026-03-02T09:00:00Z",
            superseded=True,
            lineage=[
                decision_reads.lineage(
                    origin="meeting",
                    source_title="Weekly planning",
                    speaker="Ana Diaz",
                    said_at="2026-03-02T09:00:00Z",
                    link=RECORDING,
                    offset_ms=754_000,
                )
            ],
            memory_versions=["6"],
        ),
        decision_reads.decision_version(
            version_id="r7", said_at=SAID, current=True, memory_versions=["7"]
        ),
    ],
)


def test_a_decision_history_version_cites_its_quote_and_state(reads: Reads) -> None:
    receipt = _receipt("memory.history", HISTORY, memory_key=DECISION_KEY)
    old, new = _checked(f"[memory:{DECISION_KEY}@v6] [memory:{DECISION_KEY}@v7]", [receipt])[0]
    assert old.verified and old.decision is not None
    assert (old.title, old.link, old.date) == (
        "Weekly planning",
        RECORDING,
        "2026-03-02T09:00:00+00:00",
    )
    # A history version names no one: its row's value is the decision's statement.
    assert (old.decision.state, old.decision.owner, old.decision.decision_maker) == (
        "superseded",
        "",
        "",
    )
    assert old.decision.line == (
        'Decision, meeting: "Weekly planning", said by "Ana Diaz" on 2 Mar 2026 (at 12:34)'
    )
    # A version no source names is recorded, dated when the version was said.
    assert new.verified and new.decision is not None
    assert (new.decision.origin, new.decision.state, new.date) == ("recorded", "current", SAID)
    # A history that lists no decision versions is no decision's.
    bare = _receipt("memory.history", {**HISTORY, "decision_versions": []}, memory_key=DECISION_KEY)
    (plain,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [bare])
    assert plain.verified and plain.decision is None


def _history_of_7(*lineage: dict[str, Any]) -> Receipt:
    """A memory.history read of GOT's version, current, with `lineage` as its sources."""
    history = decision_reads.history(
        [decision_reads.history_row(7, "Ship the rollout on Monday.")],
        [
            decision_reads.decision_version(
                version_id="r7",
                said_at=SAID,
                current=True,
                lineage=list(lineage),
                memory_versions=["7"],
            )
        ],
    )
    return _receipt("memory.history", history, memory_key=DECISION_KEY)


def test_a_version_read_by_key_and_by_history_takes_its_title_from_its_quotes_source(
    reads: Reads,
) -> None:
    """memory.get and memory.history match one version: memory.get's quote gives the
    fields, and the title is that of the document it is from, never another's the history
    lists."""
    stated = decision_reads.lineage(
        origin="meeting",
        source_title="Weekly planning",
        speaker="Ana Diaz",
        said_at=SAID,
        link=RECORDING,
        offset_ms=754_000,
        stance="states",
    )
    restated = decision_reads.lineage(
        origin="chat",
        source_title="Release room",
        speaker="Sam",
        said_at="2026-03-06T09:00:00Z",
        link="https://chat.example.com/m/9",
        stance="restates",
    )
    got = _receipt("memory.get", GOT, memory_key=DECISION_KEY)
    # Stated in the meeting and said again in a chat; then the chat alone, as when the
    # meeting's source is gone.
    for lineage, title in (((stated, restated), "Weekly planning"), ((restated,), "")):
        history = _history_of_7(*lineage)
        for receipts in ([got, history], [history, got]):
            (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", receipts)
            assert cited.verified and cited.decision is not None
            assert (cited.title, cited.decision.source_title) == (title, title)
            assert (cited.link, cited.date) == (f"{RECORDING}#t=754", SAID)
            assert (cited.decision.speaker, cited.decision.state) == ("Ana Diaz", "current")
            assert cited.decision.owner == "Bo Chen"


def test_a_help_citation_carries_no_item_field(reads: Reads) -> None:
    result = {"found": True, "path": "guides/tokens.md", "text": "Mint a token.", "title": "Tokens"}
    (cited,), _ = _checked("[help:docs/guides/tokens.md]", [_receipt("help.get", result)])
    assert cited.verified and _shown(cited) == EMPTY
