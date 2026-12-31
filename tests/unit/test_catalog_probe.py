"""A card's examples run as a plain reader of the source's namespace: when a run is due,
the gate that reader passes, the routing read and the read each example makes and the
principal it makes them as, each outcome and its reason, the card's place and Hit@1, the
probe row it writes, and the deferred run after a card write."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth.context import current_auth_var
from server.core import background
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError, NotFoundError, RateLimitedError
from server.core.read_envelope import Coverage, LegCoverage, LegState
from server.knowledge.api.models_catalog import ExampleResult
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import catalog_probe, catalog_stats, document_reads, knowledge_search
from server.knowledge.domain.catalog_card import (
    CardExample,
    ExpectedCall,
    ExpectedProperty,
    card_uri,
    examples_json,
    parse_examples,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.memory.app.loom_search import handler as search_handler
from server.observability import degradations
from server.operations.base import Role

ORG, NS = "acme", "support"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
SRC = KnowledgeSource(org=ORG, namespace=NS, name="tickets", kind="mcp", source_id="s_1")
EXAMPLES = examples_json(
    [
        CardExample(query="open incidents", tags=["state:open"]),
        CardExample(query="zzqx nothing", fields=["severity"]),
    ]
)


TAG = "source:tickets"


def _hit(similarity: float, *tags: str, content: str = "a ticket") -> _SearchHit:
    return _SearchHit(
        source_uri="t/1",
        chunk_idx=0,
        content=content,
        tags=list(tags),
        distance=1 - similarity,
        similarity=similarity,
    )


def _card_hit(name: str = SRC.name, namespace: str = NS) -> dict[str, Any]:
    return {
        "type": "source",
        "name": name,
        "namespace": namespace,
        "kind": "mcp",
        "state": "current",
        "source_uri": card_uri(namespace, name),
    }


def _routed(hits: list[dict[str, Any]], state: LegState = "searched") -> SearchOutput:
    """A routing read's answer: `hits` in its catalogue section, whose leg is `state`."""
    reason = "EMBED_TIMEOUT" if state == "partial" else None
    leg = LegCoverage(leg="catalog", state=state, reason=reason)
    coverage = Coverage(complete=state == "searched", legs=[leg], summary="")
    return SearchOutput.model_validate({"catalog": {"results": hits}, "coverage": coverage})


def _sha(raw: str) -> str:
    return catalog_probe.examples_sha256(parse_examples(raw))


def _probe_row(raw: str, *, failing: bool, at: datetime = NOW) -> tuple[datetime, str]:
    probe = catalog_probe.Probe(_sha(raw), (), (), failing)
    return at, probe.body()


# ---- when a run is due ----


def test_a_card_with_examples_is_due_with_no_row_another_digest_or_a_day_old_row() -> None:
    assert catalog_probe.due(EXAMPLES, None, NOW)
    assert catalog_probe.due(EXAMPLES, _probe_row("[]", failing=False), NOW)
    assert not catalog_probe.due(EXAMPLES, _probe_row(EXAMPLES, failing=True), NOW)
    hour_short = NOW - timedelta(seconds=catalog_probe.CARD_PROBE_INTERVAL_S - 3600)
    assert not catalog_probe.due(EXAMPLES, _probe_row(EXAMPLES, failing=False, at=hour_short), NOW)
    day_old = NOW - timedelta(seconds=catalog_probe.CARD_PROBE_INTERVAL_S)
    assert catalog_probe.due(EXAMPLES, _probe_row(EXAMPLES, failing=False, at=day_old), NOW)


def test_a_card_without_examples_is_due_only_while_its_last_probe_flags_it() -> None:
    """Fails when a card whose examples were removed keeps its flag, or when a card that
    never had examples is run."""
    assert not catalog_probe.due("[]", None, NOW)
    assert not catalog_probe.due("[]", _probe_row(EXAMPLES, failing=False), NOW)
    assert catalog_probe.due("[]", _probe_row(EXAMPLES, failing=True), NOW)


def test_a_stored_example_the_lint_now_catches_changes_the_digest_and_is_not_run() -> None:
    """Fails when an example the card no longer shows still runs, or when a probe made
    before the lint caught it still counts as current."""
    caught = examples_json([CardExample(query="ask loom_recall"), *parse_examples(EXAMPLES)])
    assert not catalog_probe.due(caught, _probe_row(EXAMPLES, failing=False), NOW)
    assert catalog_probe.due(caught, _probe_row(caught, failing=False), NOW)  # made before
    assert not catalog_probe.due(examples_json([CardExample(query="ask loom_recall")]), None, NOW)


class _LaterExample(CardExample):
    """An example as a later build may declare it: one field more, with a default."""

    expected: str | None = None


def test_a_field_a_later_build_adds_keeps_the_digest_of_an_example_without_it() -> None:
    """Fails when the digest covers a field left at its default, so that while two builds
    serve, each takes the other's probe rows for another list of examples and shows none,
    and once the upgrade ends every card with examples is due at once."""
    shown = parse_examples(EXAMPLES)
    later = [_LaterExample(**e.model_dump()) for e in shown]
    assert catalog_probe.examples_sha256(later) == _sha(EXAMPLES)
    later[0].expected = "a ticket"
    assert catalog_probe.examples_sha256(later) != _sha(EXAMPLES)


def test_a_row_this_build_cannot_read_is_due_again() -> None:
    assert catalog_probe.parse_probe('{"examples": [{"example": "x"}]}') is None
    assert catalog_probe.due(EXAMPLES, (NOW, '{"examples": [{"example": "x"}]}'), NOW)


def test_the_probe_principal_is_a_viewer_of_the_namespace_alone() -> None:
    auth = catalog_probe.viewer(SRC)
    assert (auth.org, auth.namespaces, auth.roles) == (ORG, (NS,), (Role.VIEWER,))
    assert auth.ns_roles == ((NS, "viewer"),)
    assert auth.subject == catalog_probe.PROBE_SUBJECT and auth.is_service_account


# ---- a run ----


class _Run:
    """The stores a run reads and writes, and the reads it makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.examples = EXAMPLES
        self.fields: str | None = None  # the newest fields row's body
        # Each query's best hit, by its similarity, or what its search raises.
        self.hits: dict[str, float | Exception] = {"open incidents": 0.9, "zzqx nothing": 0.05}
        # Each query's catalogue hits, or what the routing read raises; none by default.
        self.routes: dict[str, list[dict[str, Any]] | Exception] = {}
        self.route_leg: LegState = "searched"  # the routing read's catalogue leg
        # What a knowledge.get answers, or raises.
        self.got: KnowledgeGetOutput | Exception = KnowledgeGetOutput(found=False, source_uri="")
        self.fleet = True
        self.searches: list[tuple[KnowledgeSearchInput, Any]] = []
        self.routed: list[tuple[SearchInput, Any]] = []
        self.gets: list[KnowledgeGetInput] = []
        self.written: list[dict[str, Any]] = []
        self.gated: list[tuple[Any, Role, str, str]] = []
        self.refused: Exception | None = None  # what the namespace's gate raises
        self.noted: set[str] = set()  # queries whose search notes a part it could not read
        self.sequential: list[tuple[str, bool]] = []  # each read, and whether it was sequential

        async def read_shown_cards(org: str, namespace: str, keys: Any, **_: Any) -> Any:
            self.sequential.append(("card", sequential_reads_active()))
            return {k: {"examples": self.examples} for k in keys}

        async def newest_of(org: str, namespace: str, ids: Any, kinds: Any) -> Any:
            assert (org, list(ids)) == (ORG, [SRC.source_id])
            self.sequential.append(("fields", sequential_reads_active()))
            if "fields" in kinds and self.fields is not None:
                return {(SRC.source_id, "fields"): (NOW, self.fields)}
            return {}

        async def write_stats(rows: Any) -> None:
            self.written += [dict(r) for r in rows]

        async def check_authorized(auth: Any, role: Role, org: str, namespace: str) -> None:
            self.gated.append((auth, role, org, namespace))
            if self.refused is not None:
                raise self.refused

        async def search(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
            self.searches.append((input, current_auth_var.get()))
            self.sequential.append(("search", sequential_reads_active()))
            found = self.hits[input.query]
            if isinstance(found, Exception):
                raise found
            if input.query in self.noted:  # as `source_access.prepare` notes unread evidence
                degradations.partial("knowledge", "mirror_unread")
            # A search always ranks some copy: a far one answers nothing.
            return KnowledgeSearchOutput(results=[_hit(found, TAG)], embedding_model="m")

        async def route(input: SearchInput) -> SearchOutput:
            self.routed.append((input, current_auth_var.get()))
            self.sequential.append(("route", sequential_reads_active()))
            found = self.routes.get(input.query, [])
            if isinstance(found, Exception):
                raise found
            degradations.partial("catalog", "cards_unread")  # stays in the read's own scope
            return _routed(found, self.route_leg)

        async def get(input: KnowledgeGetInput) -> KnowledgeGetOutput:
            self.gets.append(input)
            if isinstance(self.got, Exception):
                raise self.got
            return self.got

        async def fleet() -> bool:
            return self.fleet

        monkeypatch.setattr(catalog_store, "read_shown_cards", read_shown_cards)
        monkeypatch.setattr(catalog_store, "newest_of", newest_of)
        monkeypatch.setattr(catalog_store, "write_stats", write_stats)
        monkeypatch.setattr(knowledge_search, "handle_knowledge_search", search)
        monkeypatch.setattr(search_handler, "handle_search", route)
        monkeypatch.setattr(document_reads, "handle_knowledge_get", get)
        monkeypatch.setattr(catalog_stats, "require_stats_fleet", fleet)
        monkeypatch.setattr(catalog_probe, "check_authorized", check_authorized)
        monkeypatch.setattr(knowledge_search, "_close", lambda: 0.5)

    def run(self, src: KnowledgeSource = SRC) -> catalog_probe.Probe | None:
        return asyncio.run(catalog_probe.run(src))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(monkeypatch)


def test_each_example_searches_the_sources_copies_with_its_tags_as_the_viewer(
    world: _Run,
) -> None:
    """Fails when an example searches past its source, matches any one tag rather than
    all of them, reads another namespace, reranks, or runs as the caller."""
    world.run()
    [(first, auth), (second, _)] = world.searches
    assert first.tags == ["source:tickets", "state:open"] and first.tags_every
    assert second.tags == ["source:tickets"]
    assert (first.namespace_scope, first.rerank) == ("this", "none")
    assert auth is not None and auth.subject == catalog_probe.PROBE_SUBJECT
    assert current_auth_var.get() is None  # the principal is gone after the run
    [(gated, role, org, namespace)] = world.gated  # once a run, as the transport gates
    assert (gated, role, org, namespace) == (auth, Role.VIEWER, ORG, NS)


def test_a_namespace_the_viewer_may_not_read_runs_no_example(world: _Run) -> None:
    """A collection or a restricted namespace admits only through grants, which the probe
    holds none of. Fails when the probe searches past the gate, reading what no plain
    reader reads, or when the refusal flags the card."""
    world.refused = PermissionError("principal cannot access the collection")
    with degradations.scoped():
        probe = world.run(dataclasses.replace(SRC, namespace="col-team"))
        noted = degradations.current()
    assert world.searches == [] and world.gated[0][3] == "col-team"
    assert probe is not None and not probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [("unknown", "PermissionError")] * 2
    assert noted == ["catalog_probe: example_unknown (PermissionError)"]
    assert current_auth_var.get() is None


def test_an_example_whose_nearest_copy_answers_nothing_flags_the_card(world: _Run) -> None:
    """Fails when a far hit counts as found, so a question the source does not hold
    passes, or when the flag is not written in one probe row."""
    probe = world.run()
    assert probe is not None and probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [("ok", ""), ("no_hit", "min_hits")]
    [row] = world.written
    assert (row["kind"], row["namespace"], row["home_namespace"]) == ("probe", NS, NS)
    body = json.loads(row["body"])
    assert body["examples_sha256"] == _sha(EXAMPLES)
    assert body["failing"] is True and body["missing_fields"] == []
    assert probe.line() == "1 of 2 examples failed"


def test_an_example_the_probe_cannot_run_is_unknown_and_flags_nothing(world: _Run) -> None:
    """Fails when an embedder outage flags a card, or when it goes unnoted."""
    world.hits = {"open incidents": BackendUnavailableError("embedder down"), "zzqx nothing": 0.9}
    with degradations.scoped():
        probe = world.run()
        noted = degradations.current()
    assert probe is not None and not probe.failing
    assert [r.outcome for r in probe.results] == ["unknown", "ok"]
    assert probe.results[0].reason == "BACKEND_UNAVAILABLE"
    assert noted == ["catalog_probe: example_unknown (BACKEND_UNAVAILABLE)"]


def test_a_search_that_noted_a_part_it_could_not_read_proves_nothing(world: _Run) -> None:
    """Fails when a search whose mirror evidence was unread reads as a question the source
    does not answer, which would flag the card until the next day's probe."""
    world.noted = {"zzqx nothing", "open incidents"}
    with degradations.scoped():
        probe = world.run()
        noted = degradations.current()
    assert probe is not None and not probe.failing
    # A hit still answers its question; only an empty answer is in doubt.
    assert [(r.outcome, r.reason) for r in probe.results] == [
        ("ok", ""),
        ("unknown", catalog_probe.PARTIAL),
    ]
    # The search's own note stays in its scope; the probe names the example it left open.
    assert noted == ["catalog_probe: example_unknown (partial)"]


def test_an_example_the_lint_now_catches_is_neither_run_nor_counted(world: _Run) -> None:
    """Fails when the results index the stored list rather than the one the card shows, so
    a caught example ahead of a failing one shifts every outcome off its question."""
    world.examples = examples_json(
        [CardExample(query="ask loom_recall", fields=["owner"]), *parse_examples(EXAMPLES)]
    )
    world.fields = json.dumps({"seen": ["state", "severity"]})
    probe = world.run()
    assert [i.query for i, _ in world.searches] == ["open incidents", "zzqx nothing"]
    assert probe is not None and probe.missing_fields == ()  # `owner` is the caught one's
    assert [(r.example, r.outcome) for r in probe.results] == [(0, "ok"), (1, "no_hit")]
    assert probe.examples_sha256 == _sha(EXAMPLES)


def test_the_card_and_the_fields_are_read_past_the_write_that_started_the_run(
    world: _Run,
) -> None:
    """A run starts right after a card write or a listing's fields row, and the pool spreads
    reads over replicas. Fails when a run reads the examples or the fields without
    sequential consistency, which can serve the row from before that write, or when the
    searches run under it."""
    world.fields = json.dumps({"seen": ["state"]})
    world.run()
    reads = [("card", True), ("fields", True), *[("route", False), ("search", False)] * 2]
    assert world.sequential == reads


def test_a_field_the_last_complete_listing_lacked_flags_the_card(world: _Run) -> None:
    world.hits["zzqx nothing"] = 0.9
    world.fields = json.dumps({"seen": ["label", "state"]})
    probe = world.run()
    assert probe is not None and probe.failing and probe.missing_fields == ("severity",)
    assert probe.line() == "fields missing: severity"


def test_no_field_is_missing_before_a_listing_was_read_nor_for_a_mirrored_source(
    world: _Run,
) -> None:
    world.hits["zzqx nothing"] = 0.9
    assert (probe := world.run()) is not None and probe.missing_fields == ()
    world.fields = json.dumps({"seen": []})
    mirrored = dataclasses.replace(SRC, access=MIRRORED_ACCESS)
    assert (probe := world.run(mirrored)) is not None and probe.missing_fields == ()


def test_a_card_without_examples_writes_a_row_that_clears_its_flag(world: _Run) -> None:
    world.examples = "[]"
    probe = world.run()
    assert probe is not None and not probe.failing and world.searches == []
    assert [json.loads(r["body"])["failing"] for r in world.written] == [False]


def test_nothing_runs_until_the_fleet_runs_the_stats_tables_migration(world: _Run) -> None:
    world.fleet = False
    assert world.run() is None
    assert world.searches == [] and world.written == []


def test_a_write_starts_a_deferred_run_that_notes_a_failure(
    world: _Run, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(_src: KnowledgeSource) -> None:
        raise BackendUnavailableError("down")

    async def started() -> None:
        catalog_probe.start(SRC)
        assert await background.drain_task_sets(timeout_s=5)

    world.run()
    assert len(world.written) == 1
    asyncio.run(started())
    assert len(world.written) == 2
    monkeypatch.setattr(catalog_probe, "run", fails)
    asyncio.run(started())
    assert "card probe: not run after a change: BACKEND_UNAVAILABLE" in caplog.text


async def test_the_run_a_write_starts_reads_as_the_orgs_own_and_not_the_writers(
    world: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run a card write starts belongs to no request, so its statements carry their own
    tag and the org's tenant key, and the write keeps its own. Its quota key is the one
    `customer.for_org` gives a job: the org's under the Postgres authority, none here, under
    ClickHouse alone. Fails when the run counts under the `-` tenant key: the runs of every
    org would then share the slots the tenant reserve leaves one key."""
    from server.core import ch, tenant_pool

    seen: list[tuple[str, str, str]] = []
    read = catalog_store.read_shown_cards

    async def read_shown_cards(*args: Any, **kw: Any) -> Any:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        return await read(*args, **kw)

    monkeypatch.setattr(catalog_store, "read_shown_cards", read_shown_cards)

    async def write() -> tuple[str, str, str]:
        ch.set_query_tag("knowledge.catalog.set req-1")
        ch.set_quota_key(f"{ORG}:alice")
        catalog_probe.start(SRC)
        assert await background.drain_task_sets(timeout_s=5)
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(write()) == ("knowledge.catalog.set req-1", "acme:alice", "-")
    assert seen == [(catalog_probe.ROUTE, "", ORG)]
    assert len(world.written) == 1


def test_a_probe_body_reads_back_whole() -> None:
    probe = catalog_probe.Probe(
        "d", (ExampleResult(example=0, outcome="unknown", reason="TimeoutError"),), ("x",), True
    )
    assert catalog_probe.parse_probe(probe.body()) == probe


def test_a_hit_answers_when_it_is_close_or_an_exact_key_match() -> None:
    def hit(similarity: float, keys: bool = False) -> Any:
        return SimpleNamespace(similarity=similarity, keys_matched=keys, matched_by=[])

    assert knowledge_search.answered([hit(0.05), hit(0.9)])
    assert knowledge_search.answered([hit(0.0, keys=True)])
    assert not knowledge_search.answered([hit(0.05)]) and not knowledge_search.answered([])


def test_the_hits_of_an_answers_json_that_answer_are_kept_by_the_same_rule() -> None:
    """Fails when the probe judges a search's hits as JSON by another rule than the gap
    check's, or drops a hit listed by date, which has no closeness to judge."""
    far, close = {"similarity": 0.05}, {"similarity": 0.9}
    keyed = {"similarity": 0.0, "keys_matched": ["refunds"]}
    literal = {"similarity": 0.0, "matched_by": ["literal", "words"]}
    dated = {"similarity": 0.0, "source": "knowledge_recent"}
    hits = [far, close, keyed, literal, dated, {"matched_by": ["words"]}]
    assert knowledge_search.answering(hits) == [close, keyed, literal, dated]
    assert knowledge_search.answering([]) == []


# ---- expected calls, properties and the card's place ----


def _with(*examples: CardExample) -> str:
    return examples_json(list(examples))


REFUNDS = CardExample(
    query="Where is the refund policy?",
    expected_call=ExpectedCall(op="knowledge.get", arguments={"source_uri": "refunds.md"}),
)


def test_an_expected_get_that_finds_the_sources_document_is_ok(world: _Run) -> None:
    """Fails when the expected call is not the read made, it reads past the source's
    namespace, or its found document does not count."""
    world.examples = _with(REFUNDS)
    world.got = KnowledgeGetOutput(found=True, source_uri="refunds.md", tags=[TAG])
    probe = world.run()
    assert probe is not None and not probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [("ok", "")]
    [sent] = world.gets
    assert (sent.org, sent.namespace, sent.source_uri) == (ORG, NS, "refunds.md")
    assert world.searches == []


@pytest.mark.parametrize(
    ("prop", "got", "reason"),
    [
        (None, KnowledgeGetOutput(found=False, source_uri="refunds.md"), "min_hits"),
        (
            None,
            KnowledgeGetOutput(found=True, source_uri="refunds.md", tags=["source:wiki"]),
            "from_source",
        ),
        (
            ExpectedProperty(contains="annual plans"),
            KnowledgeGetOutput(found=True, source_uri="refunds.md", tags=[TAG], content="Refunds"),
            "contains",
        ),
    ],
)
def test_a_property_miss_flags_the_card_with_its_reason(
    world: _Run, prop: ExpectedProperty | None, got: KnowledgeGetOutput, reason: str
) -> None:
    world.examples = _with(REFUNDS.model_copy(update={"expected_property": prop}))
    world.got = got
    probe = world.run()
    assert probe is not None and probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [("no_hit", reason)]
    assert probe.line() == "1 of 1 examples failed"


def test_a_read_refused_for_the_examples_sake_flags_the_card(world: _Run) -> None:
    """A 4xx other than 429 is the example's fault: it names a read no reader can make."""
    world.examples = _with(REFUNDS)
    world.got = NotFoundError("no such document")
    probe = world.run()
    assert probe is not None and probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [
        ("no_hit", "call_refused:RESOURCE_NOT_FOUND")
    ]
    world.got = PermissionError("principal cannot read it")
    assert [r.reason for r in world.run().results] == ["call_refused:AUTH_INSUFFICIENT"]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "error",
    [BackendUnavailableError("down"), RateLimitedError("busy"), PermissionError("unverified")],
)
def test_a_read_the_service_could_not_serve_is_unknown(world: _Run, error: Exception) -> None:
    """Fails when an outage, a rate refusal or an access check that could not run flags
    a card."""
    if isinstance(error, PermissionError):
        setattr(error, "unverified", True)  # noqa: B010 — as namespace_resolve marks it
    world.examples = _with(REFUNDS)
    world.got = error
    probe = world.run()
    assert probe is not None and not probe.failing
    assert [r.outcome for r in probe.results] == ["unknown"]


def test_an_argument_the_op_does_not_take_is_unknown_and_flags_nothing(world: _Run) -> None:
    """A write refuses an argument its op does not take, so a stored one is a key a later
    build's op takes. Fails when that build difference flags the card, or when the read
    runs without the argument and is judged as if the example had asked it."""
    stored = [
        {
            "query": "q",
            "expected_call": {"op": "knowledge.get", "arguments": {"source_uri": "a", "later": 1}},
        }
    ]
    world.examples = json.dumps(stored)
    with degradations.scoped():
        probe = world.run()
        noted = degradations.current()
    assert probe is not None and not probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [("unknown", "unknown_argument")]
    assert noted == ["catalog_probe: example_unknown (unknown_argument)"]
    assert world.gets == []


def test_a_value_the_op_refuses_is_the_examples_fault(world: _Run) -> None:
    """A later change to an op can refuse a value a stored example sends, as a request's
    422 does: the card is flagged, and the read is not made."""
    stored = [
        {
            "query": "q",
            "expected_call": {"op": "knowledge.get", "arguments": {"source_uri": ["a"]}},
        }
    ]
    world.examples = json.dumps(stored)
    probe = world.run()
    assert probe is not None and probe.failing
    assert [r.reason for r in probe.results] == ["call_refused:VALIDATION_FAILED"]
    assert world.gets == []


def test_a_list_call_reads_what_the_property_judges_whatever_its_fields() -> None:
    """Fails when a call's `fields` leaves a list row without the tags `from_source`
    counts or the text `contains` reads, so every row of the source misses."""

    def sent(arguments: dict[str, Any]) -> Any:
        call = ExpectedCall(op="knowledge.list", arguments=arguments)
        return catalog_probe.call_input(SRC, CardExample(query="q", expected_call=call))[1]

    assert sent({"fields": ["title", "ingested_at"]}).fields == [
        "title",
        "ingested_at",
        "tags",
        "content_preview",
    ]
    assert sent({}).fields is None  # every field already


def test_the_card_ranked_first_counts_toward_hit_at_1_in_the_body(world: _Run) -> None:
    """Fails when the place is not the card's own hit's, the routing read reads past the
    namespace or asks other sections, or Hit@1 is not in the row."""
    world.routes = {
        "open incidents": [_card_hit(), _card_hit("wiki")],
        "zzqx nothing": [_card_hit("wiki"), _card_hit(namespace="billing"), _card_hit()],
    }
    probe = world.run()
    assert probe is not None and [r.card_rank for r in probe.results] == [1, 3]
    assert probe.hit_at_1 == 0.5
    [(sent, auth), _] = world.routed
    assert (sent.org, sent.namespace, sent.sections, sent.top_k) == (ORG, NS, ["catalog"], 10)
    assert sent.namespace_scope == "this" and auth.subject == catalog_probe.PROBE_SUBJECT
    body = json.loads(world.written[0]["body"])
    assert body["hit_at_1"] == 0.5 and [e["card_rank"] for e in body["examples"]] == [1, 3]


def test_a_rank_never_fails_a_card(world: _Run) -> None:
    world.hits["zzqx nothing"] = 0.9
    world.routes = {"open incidents": [_card_hit("wiki")], "zzqx nothing": []}
    probe = world.run()
    assert probe is not None and not probe.failing
    assert [r.card_rank for r in probe.results] == [0, 0] and probe.hit_at_1 == 0.0


def test_a_routing_read_that_fails_leaves_no_rank_and_the_example_runs(world: _Run) -> None:
    world.routes = {"open incidents": BackendUnavailableError("down")}
    with degradations.scoped():
        probe = world.run()
        noted = degradations.current()
    assert probe is not None
    assert [(r.outcome, r.card_rank) for r in probe.results] == [("ok", None), ("no_hit", 0)]
    assert probe.hit_at_1 == 0.0
    # The routing read's own notes stay in its scope; the probe names its failure.
    assert noted == ["catalog_probe: route_unknown (BACKEND_UNAVAILABLE)"]


def test_the_default_call_is_the_plain_search_and_asks_as_many_hits_as_counted(
    world: _Run,
) -> None:
    """Fails when an example with neither new field sends anything but the search an
    earlier build sent, or when one whose property counts more hits than a search
    returns by default asks for fewer."""
    world.examples = _with(
        CardExample(query="open incidents", tags=["state:open"]),
        CardExample(
            query="zzqx nothing", expected_property=ExpectedProperty(min_hits=8, from_source=False)
        ),
    )
    world.run()
    [(plain, _), (counted, _)] = world.searches
    assert plain.model_fields_set == {
        "org",
        "namespace",
        "query",
        "tags",
        "tags_every",
        "rerank",
        "namespace_scope",
    }
    assert plain.tags == [TAG, "state:open"] and plain.top_k == 5
    assert counted.tags == [TAG] and counted.top_k == 8


def test_an_expected_search_is_kept_to_the_namespace_with_the_question_by_default(
    world: _Run,
) -> None:
    """Fails when an expected call's search may read every namespace of its caller, or its
    query is not the question unless its arguments name one."""
    world.examples = _with(
        CardExample(
            query="open incidents",
            expected_call=ExpectedCall(op="knowledge.search", arguments={"top_k": 3}),
        ),
        CardExample(
            query="zzqx nothing",
            expected_call=ExpectedCall(
                op="knowledge.search", arguments={"query": "open incidents"}
            ),
        ),
    )
    probe = world.run()
    [(first, _), (second, _)] = world.searches
    assert (first.query, first.top_k, first.namespace_scope) == ("open incidents", 3, "this")
    assert first.tags == [] and second.query == "open incidents"
    # A close hit of the source counts, as for the default search.
    assert probe is not None and [r.outcome for r in probe.results] == ["ok", "ok"]
    assert current_auth_var.get() is None


def test_an_expected_search_counts_only_the_hits_that_answer(world: _Run) -> None:
    """Fails when a far hit of a search ranked by meaning counts, or when a hit of a search
    by words alone, which shares the question's words, does not."""
    world.examples = _with(
        *(
            CardExample(
                query="zzqx nothing",
                expected_call=ExpectedCall(op="knowledge.search", arguments=arguments),
                expected_property=ExpectedProperty(from_source=False),
            )
            for arguments in ({}, {"search_mode": "lexical"})
        )
    )
    probe = world.run()
    assert probe is not None and [(r.outcome, r.reason) for r in probe.results] == [
        ("no_hit", "min_hits"),
        ("ok", ""),
    ]


@pytest.mark.parametrize(
    ("hit", "outcome"),
    [
        (_hit(0.05, TAG), "no_hit"),
        (_hit(0.9, TAG), "ok"),
        (_hit(0.0, TAG).model_copy(update={"keys_matched": ["refunds"]}), "ok"),
        (_hit(0.0, TAG).model_copy(update={"source": "knowledge_recent"}), "ok"),
    ],
)
def test_a_search_query_calls_knowledge_hits_count_only_when_they_answer(
    world: _Run, hit: _SearchHit, outcome: str
) -> None:
    """Fails when a far knowledge hit of a search.query call counts, as its own floor
    turned off would serve it, while the same hit of a knowledge.search call does not; or
    when a close hit, an exact-key match or a hit listed by date does not count."""
    world.examples = _with(
        CardExample(
            query="refunds",
            expected_call=ExpectedCall(op="search.query", arguments={"min_similarity": 0}),
        )
    )

    async def search_query(input: SearchInput) -> SearchOutput:
        if input.sections == ["catalog"]:
            return _routed([])
        return SearchOutput.model_validate(
            {"knowledge": {"results": [hit.model_dump(mode="json")]}}
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(search_handler, "handle_search", search_query)
        probe = world.run()
    assert probe is not None and [r.outcome for r in probe.results] == [outcome]


def test_a_search_query_call_reads_its_knowledge_section_in_the_namespace(world: _Run) -> None:
    """Fails when a search.query call reads every namespace its caller reads, or counts its
    memory section as the source's documents."""
    world.examples = _with(
        CardExample(
            query="open incidents",
            expected_call=ExpectedCall(op="search.query", arguments={"top_k": 2}),
        )
    )
    calls: list[SearchInput] = []

    async def search_query(input: SearchInput) -> SearchOutput:
        calls.append(input)
        if input.sections == ["catalog"]:
            return _routed([_card_hit()])
        return SearchOutput(memory={"results": [{"tags": [TAG]}]}, knowledge={"results": []})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(search_handler, "handle_search", search_query)
        probe = world.run()
    [_, call] = calls
    assert (call.namespace, call.namespace_scope, call.top_k, call.sections) == (
        NS,
        "this",
        2,
        None,
    )
    assert probe is not None and [(r.outcome, r.reason, r.card_rank) for r in probe.results] == [
        ("no_hit", "min_hits", 1)
    ]


def test_a_routing_read_that_served_only_the_named_cards_leaves_no_rank(world: _Run) -> None:
    """With the embedder down the catalogue section serves only the cards the question
    names and its leg is partial. Fails when the probe reads the card's absence there as
    a rank, which would put Hit@1 at 0 until the next probe."""
    world.route_leg = "partial"
    world.routes = {"open incidents": [_card_hit("wiki")], "zzqx nothing": []}
    probe = world.run()
    assert probe is not None and [r.card_rank for r in probe.results] == [None, None]
    assert probe.hit_at_1 is None
    assert json.loads(world.written[0]["body"])["hit_at_1"] is None


def test_a_model_error_a_handler_raises_is_unknown(world: _Run) -> None:
    """A handler that fails to build a model from its own data is the server's fault, which
    the transport answers with a 500. Fails when it reads as the example's refusal and
    flags the card."""
    try:
        KnowledgeGetOutput.model_validate({"found": "not a flag"})
    except PydanticValidationError as e:
        world.got = e
    world.examples = _with(REFUNDS)
    probe = world.run()
    assert probe is not None and not probe.failing
    assert [(r.outcome, r.reason) for r in probe.results] == [("unknown", "ValidationError")]
