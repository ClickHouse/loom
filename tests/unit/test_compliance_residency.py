"""The evidence pack's residency and upstream hosts: a host is all a setting or an origin
gives, the residency file names the stores, endpoints and trace destinations the settings
keep or send tenant data to (each model endpoint a call may go to, the assistant's, a
rerank endpoint's, the native providers' regions and API hosts, Cohere's rerank API, AWS
S3's region, the analyst compute, the OTLP collector and Langfuse) and none that holds
nothing or is sent nothing, is the same bytes in every org's pack and reads no org's rows,
each native source kind has a pinned origin, a source a worker holds names none, and an
org's governance file names only the upstreams its own listings show."""

from __future__ import annotations

from typing import Any

import pytest

from server.embedding import gemini
from server.insights.app import compliance_sections as sections
from server.insights.domain.compliance import Place, dsn_host, host_of, residency_rows
from server.knowledge.domain.sources import KINDS
from server.memory.app import rerank
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._compliance_world import World, pack_files, section_pages
from tests.unit._evidence_pack import SINCE, UNTIL, capture


@pytest.mark.parametrize(
    ("value", "host"),
    [
        ("https://user:secret@API.example.com/v1?key=abc", "api.example.com"),
        ("ch.example.com:8443", "ch.example.com"),
        ("ch.example.com", "ch.example.com"),
        ("http://[2001:db8::1]:9000/", "2001:db8::1"),
        ("2001:db8::1", "2001:db8::1"),
        ("[2001:db8::1]:9000", "2001:db8::1"),
        ("https://bücher.example/v1", "xn--bcher-kva.example"),
        ("https://api.example.com./v1", "api.example.com"),
        ("", ""),
        ("http://[::1", ""),
    ],
)
def test_a_url_gives_its_host_alone(value: str, host: str) -> None:
    assert host_of(value) == host


@pytest.mark.parametrize(
    ("dsn", "host"),
    [
        ("postgresql://loom:hunter2@PG.example.com:5432/loom?sslmode=require", "pg.example.com"),
        ("postgres://a:b@pg1.example.com:5432,pg2.example.com:5433/loom", "pg1.example.com"),
        ("postgres://a:b@/loom?host=pg3.example.com", "pg3.example.com"),
        (
            "host=pg.example.com port=5432 user=loom password='hun ter2' dbname=loom",
            "pg.example.com",
        ),
        ("host=2001:db8::5 dbname=loom", "2001:db8::5"),
        ("hostaddr=10.0.0.5 port=5432 user=loom password=hunter2", "10.0.0.5"),
        ("postgresql://loom:hunter2@/loom?hostaddr=2001:db8::6", "2001:db8::6"),
        ("host=/var/run/postgresql dbname=loom", ""),
        ("postgresql:///loom?host=/var/run/postgresql", ""),
        ("postgres://a:b@pg.example.com:port/loom", ""),
    ],
)
def test_a_dsn_gives_its_first_host_alone(dsn: str, host: str) -> None:
    assert dsn_host(dsn) == host


def test_the_rows_follow_the_statement_sorted_and_an_empty_host_gives_none() -> None:
    rows = residency_rows(
        "Kept in the EU.",
        [
            Place("store", "pg_dsn", "host", "pg.example.com"),
            Place("provider", "openai_base_url", "host", "llm.example.com"),
            Place("store", "document_s3_region", "region", ""),
            Place("provider", "document_extractor_url", "host", ""),
            Place("provider", "openai_base_url", "host", "llm.example.com"),
        ],
    )
    assert rows == [
        {"kind": "statement", "statement": "Kept in the EU."},
        {"kind": "provider", "setting": "openai_base_url", "host": "llm.example.com"},
        {"kind": "store", "setting": "document_s3_region", "region": ""},
        {"kind": "store", "setting": "pg_dsn", "host": "pg.example.com"},
    ]


# Settings with no store but ClickHouse's and no model endpoint but the hosted roots.
QUIET = {
    "storage": "clickhouse",
    "ch_host": "ch.example.com",
    "pg_dsn": "",
    "document_s3_bucket": "",
    "document_s3_endpoint_url": "",
    "document_s3_region": "",
    "document_extractor_url": "",
    "document_extractors_json": "{}",
    "openai_base_url": "https://llm.example.com/v1",
    "anthropic_base_url": "https://other-llm.example.com",
    "embedding_base_url": "",
    "local_llm_base_url": "http://localhost:11434/v1",
    "rerank_endpoints_json": "{}",
    "llm_provider": "openai",
    "assistant_provider": "",
    "embedding_provider": "",
    "embedding_model": "fake-ngram-3072",
    "bedrock_region": "",
    "vertex_location": "",
    "inference_gateway_required": False,
    "inference_token_url": "",
    "ch_analyst_host": "",
    "otel_enabled": True,
    "otel_exporter": "",
    "otel_exporter_otlp_endpoint": "",
    "langfuse_url": "",
    "langfuse_admin_token": "",
}


def _places(
    monkeypatch: pytest.MonkeyPatch,
    *,
    keyed: frozenset[str] = frozenset({"openai", "anthropic"}),
    cohere_key: str = "",
    **changed: Any,
) -> set[Place]:
    """The places named under QUIET with `changed`, the providers in `keyed` able to send
    (a key set, or a workload token for one) and Cohere's key `cohere_key`."""
    for name, value in {**QUIET, **changed}.items():
        monkeypatch.setattr(sections.settings, name, value)
    private = sections.settings.__pydantic_private__
    assert private is not None
    monkeypatch.setitem(private, "_dashboard_local_llm_root", "")  # none saved in the dashboard
    monkeypatch.setattr(sections, "provider_key_missing", lambda provider: provider not in keyed)
    monkeypatch.setattr(sections, "rerank_key", lambda provider: cohere_key)
    return {p for p in sections.residency_places() if p.key == "region" or p.value}


def test_the_places_are_the_stores_and_every_model_endpoint(monkeypatch) -> None:
    # A job's model may name either hosted provider, so both roots count while each can send.
    assert _places(monkeypatch) == {
        Place("store", "ch_host", "host", "ch.example.com"),
        Place("provider", "openai_base_url", "host", "llm.example.com"),
        Place("provider", "anthropic_base_url", "host", "other-llm.example.com"),
    }
    # In-process ClickHouse is no host; an endpoint left set with no bucket holds nothing.
    quiet = _places(monkeypatch, storage="chdb", document_s3_endpoint_url="https://s3.example.com")
    assert {p.setting for p in quiet} == {"openai_base_url", "anthropic_base_url"}


def test_a_hosted_root_its_provider_cannot_send_to_is_not_named(monkeypatch) -> None:
    """A call to a hosted provider with no key and no workload token runs on the fake
    client, so its root holds nothing of the deployment's: only the root of the provider
    that can send is named, whatever llm_provider says."""
    found = _places(monkeypatch, keyed=frozenset({"anthropic"}))
    assert {p.setting for p in found if p.kind == "provider"} == {"anthropic_base_url"}
    assert not any(p.kind == "provider" for p in _places(monkeypatch, keyed=frozenset()))


def test_the_assistant_and_a_rerank_endpoint_are_named(monkeypatch) -> None:
    """The assistant sends every turn to its own provider, here the local server, though
    the LLM's provider is another; a rerank endpoint receives the candidates' text."""
    found = _places(
        monkeypatch,
        assistant_provider="local",
        local_llm_base_url="http://llm.internal.example.com:11434/v1",
        rerank_endpoints_json='{"ranker": "https://rerank.example.com/v1/rerank"}',
    )
    assert ("provider", "local_llm_base_url", "host", "llm.internal.example.com") in found
    assert ("provider", "rerank_endpoints_json[ranker]", "host", "rerank.example.com") in found


def test_the_embedding_endpoint_is_named_only_while_the_compatible_embedder_sends_there(
    monkeypatch,
) -> None:
    """Only the `compatible` embedder sends to `embedding_base_url`, and only an explicit
    `embedding_provider` picks it: an endpoint left set under another embedder is sent
    nothing and names no place."""
    endpoint = Place("provider", "embedding_base_url", "host", "embed.example.com")
    url = "https://embed.example.com/v1"
    sent = _places(monkeypatch, embedding_provider="compatible", embedding_base_url=url)
    assert endpoint in sent
    for provider, model in (("", "text-embedding-3-small"), ("openai", "text-embedding-3-small")):
        found = _places(
            monkeypatch, embedding_provider=provider, embedding_model=model, embedding_base_url=url
        )
        assert endpoint not in found
    assert endpoint not in _places(monkeypatch, embedding_base_url=url)


def test_the_bucket_names_its_endpoint_or_its_aws_region(monkeypatch) -> None:
    aws = _places(monkeypatch, document_s3_bucket="packs", document_s3_region="eu-west-1")
    assert ("store", "document_s3_region", "region", "eu-west-1") in aws
    own = _places(
        monkeypatch,
        document_s3_bucket="packs",
        document_s3_endpoint_url="https://u:p@objects.example.com:9000",
    )
    assert ("store", "document_s3_endpoint_url", "host", "objects.example.com") in own
    assert not any(p.setting == "document_s3_region" for p in own)


def test_the_native_providers_name_their_region_or_api_host(monkeypatch) -> None:
    bedrock = _places(monkeypatch, llm_provider="bedrock", bedrock_region="eu-central-1")
    assert ("provider", "bedrock_region", "region", "eu-central-1") in bedrock
    # The SDK's own region, with none set, is named as an empty region.
    assert ("provider", "bedrock_region", "region", "") in _places(
        monkeypatch, assistant_provider="bedrock"
    )
    vertex = _places(monkeypatch, vertex_location="europe-west4")
    assert ("provider", "vertex_location", "region", "europe-west4") in vertex
    embeds = _places(monkeypatch, embedding_provider="gemini")
    assert ("provider", "embedding_provider", "host", host_of(gemini.ORIGIN)) in embeds
    # The setting that places it: the model, where it implies the provider.
    implied = _places(monkeypatch, embedding_model="gemini-embedding-001")
    assert ("provider", "embedding_model", "host", host_of(gemini.ORIGIN)) in implied
    idle = _places(monkeypatch)
    assert not any(
        p.setting in {"bedrock_region", "vertex_location", "embedding_provider"} for p in idle
    )
    # A model name that implies no provider is refused where the embedder is built, and
    # names no place here.
    unknown = _places(monkeypatch, embedding_model="custom-embedder")
    assert {p.setting for p in unknown} == {p.setting for p in idle}


def test_cohere_reranking_names_its_api_host_while_it_may_send(monkeypatch) -> None:
    """A namespace may pick `builtin:cohere` while its key is set, which sends the
    candidates' text to Cohere's API; the gateway refuses that choice when required."""
    cohere = Place("provider", "COHERE_API_KEY", "host", host_of(rerank.COHERE_ORIGIN))
    assert cohere in _places(monkeypatch, cohere_key="cohere-key")
    assert cohere not in _places(monkeypatch)
    gated = _places(monkeypatch, cohere_key="cohere-key", inference_gateway_required=True)
    assert cohere not in gated


def test_the_analyst_compute_and_the_trace_destinations_are_named(monkeypatch) -> None:
    """The analyst compute runs statements on the same data; spans, which name the org and
    the user and may carry prompt text, go to the OTLP collector while they are exported
    there and to Langfuse while it is configured."""
    found = _places(
        monkeypatch,
        ch_analyst_host="analyst.example.com",
        otel_exporter_otlp_endpoint="https://u:p@otel.example.com:4318/",
        langfuse_url="https://traces.example.com",
        langfuse_admin_token="pk-lf-1:sk-lf-2",
    )
    assert {
        Place("store", "ch_analyst_host", "host", "analyst.example.com"),
        Place("telemetry", "otel_exporter_otlp_endpoint", "host", "otel.example.com"),
        Place("telemetry", "langfuse_url", "host", "traces.example.com"),
    } <= found
    # In-process ClickHouse, spans written to ClickHouse and a Langfuse URL with no key
    # name none of them, and neither does a collector with OTel off.
    quiet = _places(
        monkeypatch,
        storage="chdb",
        ch_analyst_host="analyst.example.com",
        otel_exporter="ch",
        otel_exporter_otlp_endpoint="https://otel.example.com",
        langfuse_url="https://traces.example.com",
    )
    assert {p.setting for p in quiet} == {"openai_base_url", "anthropic_base_url"}
    off = _places(monkeypatch, otel_enabled=False, otel_exporter_otlp_endpoint="otel.example.com")
    assert "otel_exporter_otlp_endpoint" not in {p.setting for p in off}


def test_an_extractor_and_each_routed_extractor_are_named(monkeypatch) -> None:
    found = _places(
        monkeypatch,
        document_extractor_url="http://extractor.example.com:8080",
        document_extractors_json='{"audio": "https://transcriber.example.com"}',
    )
    assert ("provider", "document_extractor_url", "host", "extractor.example.com") in found
    assert (
        "provider",
        "document_extractors_json[audio]",
        "host",
        "transcriber.example.com",
    ) in found


async def test_the_residency_file_is_the_same_in_every_pack_and_reads_no_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_read(*args: Any, **kw: Any) -> None:
        raise AssertionError("the residency section reads no listing")

    monkeypatch.setattr(sections, "answer", no_read)
    monkeypatch.setattr(sections.settings, "deployment_residency_statement", "Kept in the EU.")
    monkeypatch.setattr(
        sections.settings, "pg_dsn", "postgresql://loom:hunter2@pg.example.com/loom"
    )
    acme, globex = (
        await section_pages("residency", "acme"),
        await section_pages("residency", "globex"),
    )
    assert acme == globex and len(acme) == 1
    assert acme[0][0] == {"kind": "statement", "statement": "Kept in the EU."}
    assert {"kind": "store", "setting": "pg_dsn", "host": "pg.example.com"} in acme[0]
    estimate = await sections.READERS["residency"].estimate("acme", sections.Window(SINCE, UNTIL))
    assert estimate == sections.ROW_BYTES["residency"]


def test_every_native_kind_has_a_pinned_origin() -> None:
    assert set(sections.KIND_ORIGINS) == set(KINDS)
    assert all(host_of(origin) for origin in sections.KIND_ORIGINS.values())


def test_a_source_a_worker_holds_names_no_upstream() -> None:
    # The listing answers kind `mcp` for every worker row, whatever marks it as one.
    for mode in ("worker", "shared"):
        worker = sections._source_row(
            "team", {"name": "crm", "kind": "mcp", "credential_mode": mode}
        )
        assert (worker["upstream_host"], worker["held_by"]) == ("", "source_worker")
    native = sections._source_row(
        "team", {"name": "chat", "kind": "slack", "credential_mode": "shared"}
    )
    assert native["upstream_host"] == host_of(sections.KIND_ORIGINS["slack"])
    assert "held_by" not in native


def test_a_live_source_names_its_host_only_where_the_listing_shows_it() -> None:
    shown = sections._live_row("team", {"name": "m", "host": "DB.example.com"})
    assert shown["upstream_host"] == "db.example.com"
    withheld = sections._live_row("team", {"name": "m", "host": None})
    assert "upstream_host" not in withheld


async def test_an_orgs_governance_names_only_its_own_upstreams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Org O's pack names its native source's origin and its live source's host; org O2's
    live source on its own host appears in no file of O's pack, and the residency file is
    the same bytes in both packs."""
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    world = World().install(monkeypatch)
    for org, host in (("acme", "warehouse.acme.example.com"), ("globex", "db.globex.example.com")):
        world.namespaces[org] = ["team"]
        world.serve(
            "knowledge.source.list",
            org,
            "team",
            {"sources": [{"name": "chat", "kind": "slack", "credential_mode": "shared"}]},
        )
        world.serve(
            "live.source.list",
            org,
            "team",
            {"sources": [{"name": "metrics", "engine": "clickhouse", "host": host}]},
        )
    acme, globex = await pack_files("acme"), await pack_files("globex")
    assert b"warehouse.acme.example.com" in acme["governance.jsonl"]
    assert host_of(sections.KIND_ORIGINS["slack"]).encode() in acme["governance.jsonl"]
    assert not any(b"globex" in data for data in acme.values())
    assert acme["residency.jsonl"] == globex["residency.jsonl"]
    assert {org for _, org, _, _ in world.calls} == {"acme", "globex"}
