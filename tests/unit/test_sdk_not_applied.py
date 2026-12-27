"""The SDK raises when an answer shows a field the call sent was not applied: a server a
release behind names an unknown top-level field in `ignored_args` and drops a field of
each bulk entry without naming it, answering without the field only a build that read
it sends (`outcome`, `outcomes`)."""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from loom import Agent, LoomError, NotAppliedError, OlderReplicaError, cli
from loom._not_applied import check_applied, not_applied, sent_fields
from loom.transport import Transport

# What an older replica answers: the write stored, no `outcome`, the field named.
N1_UPSERT = {"doc_id": "d", "chunks_created": 1, "ignored_args": ["expected_revision"]}
# What an older replica answers a bulk add: no `outcomes`, the entry field dropped unnamed.
N1_BULK = {"written": [{"source_uri": "a", "doc_id": "d", "chunks_created": 1}]}
N_UPSERT = {"doc_id": "d", "outcome": "published", "revision": 7, "written": True}
N_BULK = {**N1_BULK, "outcomes": [{"source_uri": "a", "outcome": "published", "revision": 1}]}
GUARDED_ENTRY = {"content": "x", "source_uri": "a", "expected_revision": 0}


def _post(
    op: str,
    payload: dict[str, Any],
    answer: dict[str, Any],
    *,
    hook_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    async def call() -> dict[str, Any]:
        t = Transport("http://loom.test", retry={"max_attempts": 1})
        t._client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json=answer, headers={"X-Request-Id": "rid-1"})
            ),
            base_url="http://loom.test",
        )
        if hook_headers is not None:

            async def hook(_op: str, _payload: dict[str, Any]) -> dict[str, str]:
                return hook_headers

            t.before_post = hook
        try:
            return await t.post(f"/v1/{op}", payload)
        finally:
            await t.close()

    return asyncio.run(call())


@pytest.mark.parametrize(
    "op", ["knowledge.add", "knowledge.upsert", "knowledge.delete", "knowledge.update_metadata"]
)
def test_guarded_upsert_on_n1_raises_older_replica(op: str) -> None:
    """Fails when a guarded write an older replica stored unguarded reaches the caller as
    an answer: it must raise, say the write was stored, and not be resent."""
    with pytest.raises(OlderReplicaError) as raised:
        _post(op, {"source_uri": "a", "expected_revision": 6}, N1_UPSERT)
    err = raised.value
    assert isinstance(err, NotAppliedError) and isinstance(err, LoomError)
    assert (err.fields, err.field, err.stored) == (
        ("expected_revision",),
        "expected_revision",
        True,
    )
    assert (err.code, err.request_id, err.status) == ("GUARD_NOT_APPLIED", "rid-1", 200)
    assert (err.category, err.retryable) == ("dependency", False)
    assert str(err) == (
        f"{op}: stored without the expected_revision check by an older replica; read it back"
    )


def test_guarded_bulk_add_on_n1_raises() -> None:
    """Fails when a bulk add whose entry sent `expected_revision` is taken from an answer
    without `outcomes`: the older replica dropped the entry's guard without naming it."""
    payload = {"entries": [{"content": "y", "source_uri": "b"}, GUARDED_ENTRY]}
    with pytest.raises(OlderReplicaError) as raised:
        _post("knowledge.bulk_add", payload, N1_BULK)
    assert (raised.value.fields, raised.value.stored) == (("expected_revision",), True)


@pytest.mark.parametrize(
    ("op", "payload", "answer"),
    [
        ("knowledge.upsert", {"source_uri": "a"}, N1_UPSERT | {"ignored_args": []}),
        ("knowledge.upsert", {"source_uri": "a", "expected_revision": None}, N1_UPSERT),
        ("knowledge.bulk_add", {"entries": [{"content": "y", "source_uri": "b"}]}, N1_BULK),
        (
            "knowledge.bulk_add",
            {"entries": [{**GUARDED_ENTRY, "expected_revision": None}]},
            N1_BULK,
        ),
        # An op the table does not list is never checked.
        ("knowledge.restore", {"source_uri": "a", "expected_revision": 3}, {"restored": True}),
    ],
)
def test_unguarded_call_on_n1_passes(
    op: str, payload: dict[str, Any], answer: dict[str, Any]
) -> None:
    assert _post(op, payload, answer) == answer


@pytest.mark.parametrize(
    ("op", "payload", "answer"),
    [
        ("knowledge.upsert", {"source_uri": "a", "expected_revision": 6}, N_UPSERT),
        ("knowledge.upsert", {"source_uri": "a", "expected_revision": 0}, N_UPSERT),
        ("knowledge.bulk_add", {"entries": [GUARDED_ENTRY]}, N_BULK),
    ],
)
def test_n_answer_passes(op: str, payload: dict[str, Any], answer: dict[str, Any]) -> None:
    assert _post(op, payload, answer) == answer


def test_an_ignored_field_raises_even_with_its_proof() -> None:
    """Fails when an answer that names a sent field in `ignored_args` passes because it
    carries the proof field for another reason."""
    with pytest.raises(OlderReplicaError):
        _post("knowledge.upsert", {"expected_revision": 6}, N_UPSERT | N1_UPSERT)


@pytest.mark.parametrize(
    ("op", "payload", "answer"),
    [
        ("knowledge.upsert", {"expected_revision": 6}, N_UPSERT | {"outcome": None}),
        ("knowledge.bulk_add", {"entries": [GUARDED_ENTRY]}, N_BULK | {"outcomes": None}),
    ],
)
def test_a_null_proof_is_not_applied(
    op: str, payload: dict[str, Any], answer: dict[str, Any]
) -> None:
    """Fails when an answer whose proof field is null passes: the write answer fields
    default to null on the wire, so null proves no more than an absent field."""
    with pytest.raises(OlderReplicaError):
        _post(op, payload, answer)


def test_a_field_without_a_proof_is_named_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """A checked field with no proof is told by `ignored_args` alone; a read stores
    nothing, so its error is retryable, and the message names every field."""
    monkeypatch.setattr(
        "loom.ops.APPLIED_FIELDS", {"knowledge.list": {"delimiter": "", "lines": ""}}
    )
    sent = {"delimiter": "/", "lines": {"start": 1, "end": 2}}
    with pytest.raises(NotAppliedError) as raised:
        check_applied("knowledge.list", sent, {"ignored_args": ["lines", "delimiter"]})
    err = raised.value
    assert type(err) is NotAppliedError
    assert (err.fields, err.stored, err.code) == (("delimiter", "lines"), False, "NOT_APPLIED")
    assert (err.category, err.retryable) == ("dependency", True)
    assert str(err) == (
        "knowledge.list: this server does not support delimiter, lines; it answered without them"
    )
    check_applied("knowledge.list", sent, {"ignored_args": []})


def test_set_pr_decisions_read_back_not_applied() -> None:
    """Fails when a read-back switch an older replica answered without (it stores offers
    alone) reaches the caller as stored; an answer that carries `read_back` passes."""
    n1 = {"org": "acme", "namespace": "code-shop", "offers": False, "previous_offers": True}
    with pytest.raises(NotAppliedError) as raised:
        _post("code.repo.set_pr_decisions", {"offers": False, "read_back": True}, n1)
    assert raised.value.fields == ("read_back",)
    n = n1 | {"read_back": True, "previous_read_back": False}
    assert _post("code.repo.set_pr_decisions", {"offers": False, "read_back": True}, n) == n
    assert _post("code.repo.set_pr_decisions", {"offers": False}, n1) == n1


# A setting each op's server a release behind reads, sent beside the opt-out fields: that
# server refuses a `collection.settings_set` without an archive field with 422.
OPT_OUT_OPS = {
    "namespace.register": {"retention_days": 30},
    "collection.settings_set": {"archived_on": "2030-01-01"},
}


@pytest.mark.parametrize("op", OPT_OUT_OPS)
def test_an_opt_out_change_an_older_server_ignored_raises(op: str) -> None:
    """Fails when an answer that names an attribution opt-out list or `dry_run` in
    `ignored_args` reaches the caller as applied: a server a release behind changes no
    list and writes the call's other settings, a dry run's included. A current server's
    answers are returned: the dry run's and the confirmed write's, each with its preview,
    and an empty list's without one, since it changes nothing."""
    base = {"org": "acme", "namespace": "support", **OPT_OUT_OPS[op]}
    sent = {**base, "attribution_opt_out_add": ["ana@example.com"], "dry_run": True}
    older = {"namespace": "support", "ignored_args": ["attribution_opt_out_add", "dry_run"]}
    with pytest.raises(NotAppliedError) as raised:
        _post(op, sent, older)
    err = raised.value
    assert type(err) is NotAppliedError
    assert (err.fields, err.stored, err.code) == (
        ("attribution_opt_out_add", "dry_run"),
        True,
        "NOT_APPLIED",
    )
    assert str(err) == (
        f"{op}: this server does not support attribution_opt_out_add, dry_run; it stored "
        "the write without them"
    )
    with pytest.raises(NotAppliedError) as raised:
        _post(op, {**base, "dry_run": True}, {"namespace": "support", "ignored_args": ["dry_run"]})
    assert raised.value.fields == ("dry_run",)
    counts = {"meeting_maps": 3, "held": 1, "mirrored": False, "added": 1, "removed": 0}
    dry = {"namespace": "support", "attribution_preview": {**counts, "preview_sha256": "a" * 64}}
    assert _post(op, sent, dry) == dry
    confirmed = {"namespace": "support", "attribution_preview": {**counts, "preview_sha256": ""}}
    confirm = {**base, "attribution_opt_out_add": ["ana@example.com"], "preview_sha256": "a" * 64}
    assert _post(op, confirm, confirmed) == confirmed
    empty = {**base, "attribution_opt_out_add": [], "attribution_opt_out_remove": []}
    unchanged = {"namespace": "support", "attribution_preview": None}
    assert _post(op, empty, unchanged) == unchanged


def test_a_dry_run_of_an_assignment_a_server_stored_raises() -> None:
    """Fails when the answer of a server that stored the assignment a `stewardship.assign`
    dry run asked it to judge reaches the caller as a dry run's: that server answers
    without `dry_run`, whether or not it names the field in `ignored_args`. The dry run a
    current server answers, and a write that sends no `dry_run`, are returned."""
    assignment = {"target_kind": "namespace", "steward": "ana@example.com"}
    for older in ({"changed": True, "ignored_args": ["dry_run"]}, {"changed": True}):
        with pytest.raises(NotAppliedError) as raised:
            _post("stewardship.assign", {**assignment, "dry_run": True}, older)
        err = raised.value
        assert type(err) is NotAppliedError
        assert (err.fields, err.stored, err.retryable) == (("dry_run",), True, False)
        assert str(err) == (
            "stewardship.assign: this server does not support dry_run; it stored the write "
            "without it"
        )
    judged = {"changed": True, "dry_run": True}
    assert _post("stewardship.assign", {**assignment, "dry_run": True}, judged) == judged
    assert _post("stewardship.assign", assignment, {"changed": True}) == {"changed": True}


def test_a_person_filter_an_older_server_ignored_raises() -> None:
    """Fails when an `erasure.list` page that names a sent `person_email` in
    `ignored_args` reaches the caller as the person's erasures: that server listed every
    erasure the caller may see. The applied page, and one whose `ignored_args` names a
    field the call did not send, are returned."""
    sent = {"person_email": "ada@example.com"}
    with pytest.raises(NotAppliedError) as raised:
        _post("erasure.list", sent, {"rows": [], "ignored_args": ["person_email"]})
    err = raised.value
    assert type(err) is NotAppliedError
    assert (err.fields, err.stored, err.retryable) == (("person_email",), False, True)
    assert str(err) == (
        "erasure.list: this server does not support person_email; it answered without it"
    )
    assert _post("erasure.list", sent, {"rows": []}) == {"rows": []}
    unsent = {"rows": [], "ignored_args": ["person_email"]}
    assert _post("erasure.list", {"status": "done"}, unsent) == unsent


def test_a_push_scheme_an_older_server_ignored_raises() -> None:
    """Fails when a `knowledge.source.push_configure` answer that names a sent `scheme`
    in `ignored_args` reaches the caller as a Standard Webhooks setup: that server set up
    the provider's own scheme, whose signatures the sender never makes. A current
    server's answer is returned."""
    sent = {"name": "issues", "enabled": True, "scheme": "standard_webhooks"}
    older = {"status": "pending", "provider": "linear", "ignored_args": ["scheme"]}
    with pytest.raises(NotAppliedError) as raised:
        _post("knowledge.source.push_configure", sent, older)
    err = raised.value
    assert (err.fields, err.stored) == (("scheme",), True)
    assert str(err) == (
        "knowledge.source.push_configure: this server does not support scheme; it stored "
        "the write without it"
    )
    current = {"status": "pending", "provider": "linear", "scheme": "standard_webhooks"}
    assert _post("knowledge.source.push_configure", sent, current) == current


def test_an_import_end_an_older_server_dropped_raises() -> None:
    """Fails when an import answer without `valid_to_written` reaches the caller as one
    that stored the ends its entries named: a server a release behind drops a field of
    each entry without naming it and writes the entries with no end. An import naming
    no end, and the answer of a server that read the field, are returned."""
    ended = {"entries": [{"value": "a"}, {"value": "b", "valid_to": "2024-06-01T10:00:00Z"}]}
    older = {"totals": {"written": 2}, "results": []}
    with pytest.raises(NotAppliedError) as raised:
        _post("memory.import", ended, older)
    err = raised.value
    assert (err.fields, err.stored) == (("valid_to",), True)
    assert str(err) == (
        "memory.import: this server does not support valid_to; it stored the write without it"
    )
    assert _post("memory.import", {"entries": [{"value": "a"}]}, older) == older
    applied = {**older, "valid_to_written": 1}
    assert _post("memory.import", ended, applied) == applied


@pytest.mark.parametrize("op", ["memory.update", "memory.update_by_id"])
@pytest.mark.parametrize(
    ("sent", "span"),
    [
        (
            {"valid_to": "2025-06-01T00:00:00Z"},
            {"valid_at": None, "valid_to": "2025-06-01T00:00:00"},
        ),
        ({"clear_valid_to": True}, {"valid_at": None, "valid_to": None}),
    ],
    ids=["end", "reopen"],
)
def test_an_update_validity_an_older_server_did_not_apply_raises(
    op: str, sent: dict[str, Any], span: dict[str, Any]
) -> None:
    """Fails when an update answer without `span` reaches the caller as one that applied
    the validity it sent: a server a release behind answers a committed replay with
    neither `span` nor `ignored_args`."""
    applied = {"updated": True, "new_version": 2, "span": span}
    assert _post(op, sent, applied) == applied
    replayed = {"updated": True, "new_version": 2, "idempotent_replay": "committed"}
    named = {**applied, "ignored_args": list(sent)}
    for older in (replayed, named):
        with pytest.raises(NotAppliedError) as raised:
            _post(op, sent, older)
        assert (raised.value.fields, raised.value.stored) == (tuple(sent), True)
    assert _post(op, {"tags": ["t"]}, replayed) == replayed


@pytest.mark.parametrize("op", ["memory.set", "memory.bulk_set", "working_memory.append"])
def test_a_per_item_outcome_an_older_server_ignored_raises(op: str) -> None:
    """Fails when a write whose answer names a sent `per_item_outcome` in `ignored_args`
    reaches the caller as applied: that server stored the write as it labels any write.
    An answer without the name is returned, whether or not it carries `applied`."""
    sent = {"key": "k", "value": "v", "per_item_outcome": "kept"}
    with pytest.raises(NotAppliedError) as raised:
        _post(op, sent, {"stored": True, "ignored_args": ["per_item_outcome"]})
    err = raised.value
    assert type(err) is NotAppliedError
    assert (err.fields, err.stored, err.code) == (("per_item_outcome",), True, "NOT_APPLIED")
    assert _post(op, sent, {"stored": True}) == {"stored": True}
    served = {"field": "per_item_outcome", "requested": "kept", "served": "labelled"}
    applied = {"stored": True, "applied": [served | {"reason": "no_person"}]}
    assert _post(op, sent, applied) == applied


def test_an_audience_header_the_answer_does_not_echo_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the transport does not check the headers it sent: an op whose row names
    `audience` raises when the request carried `X-Loom-Audience` (here from the
    `before_post` hook, in any case) and the answer echoes no `audience`, and returns the
    answer that echoes it. A request without the header sends no audience."""
    monkeypatch.setattr("loom.ops.APPLIED_FIELDS", {"memory.search": {"audience": "audience"}})
    header = {"x-loom-AUDIENCE": "group:g1"}
    with pytest.raises(NotAppliedError) as raised:
        _post("memory.search", {"query": "q"}, {"results": []}, hook_headers=header)
    assert (raised.value.fields, raised.value.stored) == (("audience",), False)
    echoed = {"results": [], "audience": ["group:g1"]}
    assert _post("memory.search", {"query": "q"}, echoed, hook_headers=header) == echoed
    assert _post("memory.search", {"query": "q"}, {"results": []}) == {"results": []}


# What a build before audiences answers a search that names one: the field named, no echo.
N1_AUDIENCE = {"results": [], "ignored_args": ["audience"]}
N_AUDIENCE = {"results": [], "audience": "group:g"}


def _audience_server(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
) -> list[httpx.Request]:
    """Every request an Agent built after this sends, each answered with `answer`."""
    seen: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    return seen


def _agent(**options: Any) -> Agent:
    return Agent("acme", "docs", "a", base_url="http://loom.test", api_key="k", **options)


async def test_an_agent_audience_is_sent_on_every_call_and_its_echo_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an Agent built with an audience leaves it off a call, or takes a content
    answer that does not echo it as one kept to the audience. An op that answers no
    content carries the header and needs no echo."""
    seen = _audience_server(monkeypatch, N_AUDIENCE)
    async with _agent(audience=" group:g ") as a:
        assert await a.call("search.query", query="q") == N_AUDIENCE
        await a.call("ops.capabilities")
    assert [r.headers.get("X-Loom-Audience") for r in seen] == ["group:g", "group:g"]
    _audience_server(monkeypatch, {"results": []})
    async with _agent(audience="group:g") as a:
        await a.call("ops.capabilities")
        with pytest.raises(NotAppliedError) as raised:
            await a.call("search.query", query="q")
    assert (raised.value.fields, raised.value.stored) == (("audience",), False)


@pytest.mark.parametrize(
    ("env", "given", "sent"),
    [
        ("everyone", None, "everyone"),
        ("everyone", "", None),
        ("everyone", "group:g", "group:g"),
        (None, None, None),
    ],
)
async def test_loom_audience_is_the_agent_default(
    monkeypatch: pytest.MonkeyPatch, env: str | None, given: str | None, sent: str | None
) -> None:
    if env is None:
        monkeypatch.delenv("LOOM_AUDIENCE", raising=False)
    else:
        monkeypatch.setenv("LOOM_AUDIENCE", env)
    seen = _audience_server(monkeypatch, {"results": [], "audience": sent})
    async with _agent(audience=given) as a:
        await a.call("search.query", query="q")
    assert seen[0].headers.get("X-Loom-Audience") == sent


@pytest.mark.parametrize("by", ["field", "header"])
async def test_an_audience_an_older_server_ignored_raises(
    monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """Fails when a search a build before audiences answered, which names `audience` in
    `ignored_args` and echoes none, reaches the caller: that answer was kept to the caller
    alone, not to who will read it. The current build's echo returns."""
    options: dict[str, Any] = {"audience": "group:g"} if by == "header" else {}
    body = {"query": "q", **({"audience": "group:g"} if by == "field" else {})}
    _audience_server(monkeypatch, N1_AUDIENCE)
    async with _agent(**options) as a:
        with pytest.raises(NotAppliedError) as raised:
            await a.call("search.query", body)
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("audience",), False, "NOT_APPLIED")
    _audience_server(monkeypatch, N_AUDIENCE)
    async with _agent(**options) as a:
        assert await a.call("search.query", body) == N_AUDIENCE


def _download_server(monkeypatch: pytest.MonkeyPatch, echo: str | None) -> list[httpx.Request]:
    """Every request an Agent built after this sends, each answered with the file's bytes
    and, unless `echo` is None, the audience echo a current server's download sets."""
    seen: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        headers = {"X-Request-Id": "rid-d"} | ({"X-Loom-Audience": echo} if echo else {})
        return httpx.Response(200, content=b"# Notes\n", headers=headers)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    return seen


async def test_a_download_with_an_audience_requires_its_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a download sent with an audience returns the file of a server that does
    not echo it, which served the file for the caller alone, or when a download sent with
    none needs an echo."""
    seen = _download_server(monkeypatch, "group:g")
    async with _agent(audience="group:g") as a:
        assert await a.knowledge.download("repo://a.md") == b"# Notes\n"
    assert seen[0].headers.get("X-Loom-Audience") == "group:g"
    _download_server(monkeypatch, None)
    async with _agent(audience="group:g") as a:
        with pytest.raises(NotAppliedError) as raised:
            await a.knowledge.download("repo://a.md")
    err = raised.value
    assert (err.fields, err.stored, err.request_id, err.status) == (
        ("audience",),
        False,
        "rid-d",
        200,
    )
    assert str(err) == (
        "knowledge.download: this server does not support audience; it answered without it"
    )
    _download_server(monkeypatch, None)
    async with _agent(audience="") as a:
        assert await a.knowledge.download("repo://a.md") == b"# Notes\n"


async def test_an_audience_goes_to_no_route_that_answers_no_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an Agent built with an audience sends it to a route outside the op
    registry that answers no content, which refuses the header, or leaves it off the
    download or the assistant's chat."""
    seen = _download_server(monkeypatch, "group:g")
    async with _agent(audience="group:g") as a:
        await a.transport.request("GET", "/v1/me/default-namespace")
        await a.transport.request("POST", "/v1/knowledge.upload", content=b"x")
        await a.knowledge.download("repo://a.md")
        await a.transport.request("POST", "/v1/assistant/chat/completions", json={})
    assert [r.headers.get("X-Loom-Audience") for r in seen] == [None, None, "group:g", "group:g"]


@pytest.mark.parametrize("audience", ["group:a\nb", "group:\u00e9"])
def test_an_audience_that_is_no_header_text_is_refused_when_built(
    monkeypatch: pytest.MonkeyPatch, audience: str
) -> None:
    """Fails when a value no header can carry is taken, or its refusal leaves out
    `LOOM_AUDIENCE`, which an Agent given no audience reads."""
    refused = r"^Transport: audience \(or LOOM_AUDIENCE\) must be printable ASCII"
    with pytest.raises(LoomError, match=refused):
        Transport("http://loom.test", audience=audience)
    monkeypatch.setenv("LOOM_AUDIENCE", audience)
    with pytest.raises(LoomError, match=refused):
        _agent()


def test_not_applied_keeps_sent_order() -> None:
    answer = {"ignored_args": ["b", "z", "a"]}
    assert not_applied(answer, ["a", "b", "c"]) == ["a", "b"]
    assert not_applied({}, ["a"]) == []


def test_sent_fields_reads_values_and_entries() -> None:
    checked = {"expected_revision": "outcome", "entries[].expected_revision": "outcomes"}
    assert sent_fields(checked, {"expected_revision": 0}) == ["expected_revision"]
    assert sent_fields(checked, {"entries": [{}, {"expected_revision": 2}]}) == [
        "entries[].expected_revision"
    ]
    assert sent_fields(checked, {"expected_revision": None, "entries": [{"x": 1}]}) == []


async def test_knowledge_client_sends_expected_revision_only_when_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `add`, `upsert` or `delete` drops a given `expected_revision` (0
    included), or sends one the caller did not give: an unguarded write must reach an
    older server with no field it would name as ignored."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        sent.append((req.url.path.removeprefix("/v1/"), json.loads(req.content)))
        return httpx.Response(200, json={"outcome": "published", "revision": 1, "written": True})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.knowledge.add("t", source_uri="u", expected_revision=0)
        await a.knowledge.upsert("t", source_uri="u", expected_revision=6)
        await a.knowledge.delete("u", expected_revision=7)
        await a.knowledge.add("t", source_uri="u")
        await a.knowledge.upsert("t", source_uri="u")
        await a.knowledge.delete("u")
    assert [(op, body.get("expected_revision", "absent")) for op, body in sent] == [
        ("knowledge.add", 0),
        ("knowledge.upsert", 6),
        ("knowledge.delete", 7),
        ("knowledge.add", "absent"),
        ("knowledge.upsert", "absent"),
        ("knowledge.delete", "absent"),
    ]


async def test_knowledge_client_sends_decisions_only_when_they_name_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `add` or `upsert` drops given `decisions`, or sends none or `[]`: that
    adds nothing, and an older server would name it ignored and the call would raise."""
    key = "decision:" + "a" * 16
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = ["decisions"] if "decisions" in body else []
        return httpx.Response(200, json={"written": True, "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.knowledge.add("t", source_uri="u", decisions=[])
        await a.knowledge.upsert("t", source_uri="u")
        with pytest.raises(NotAppliedError):
            await a.knowledge.upsert("t", source_uri="u", decisions=[key])
    assert [body.get("decisions", "absent") for body in sent] == ["absent", "absent", [key]]


async def test_a_review_brief_in_call_order_from_an_older_server_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `review_brief` sends `order` for the stored order (an older server would
    name it ignored), or takes an answer that names a sent `order` in `ignored_args` as
    one in call order: that server answered the stored order."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = ["order"] if "order" in body else []
        return httpx.Response(200, json={"pr_number": 7, "sections": {}, "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.code.review_brief(7)
        await a.code.review_brief(7, order="stored")
        with pytest.raises(NotAppliedError) as raised:
            await a.code.review_brief(7, order="reading")
    assert [body.get("order", "absent") for body in sent] == ["absent", "absent", "reading"]
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("order",), False, "NOT_APPLIED")
    assert str(err) == (
        "code.review_brief: this server does not support order; it answered without it"
    )


async def test_a_search_an_older_server_answered_without_its_window_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory.search` takes an answer that names a sent `since` or `until` in
    `ignored_args` as a windowed one: that server answered hits of any date. A search
    with no window sends neither field and passes."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = [f for f in ("since", "until") if f in body]
        return httpx.Response(200, json={"results": [], "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.memory.search("what did we decide")
        with pytest.raises(NotAppliedError) as raised:
            await a.memory.search(
                "what did we decide",
                since=datetime(2026, 11, 2, tzinfo=UTC),
                until=datetime(2026, 11, 11, tzinfo=UTC),
            )
    assert [("since" in body, "until" in body) for body in sent] == [
        (False, False),
        (True, True),
    ]
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("since", "until"), False, "NOT_APPLIED")


async def test_a_tag_filter_an_older_server_ignored_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory.search` takes an answer that names a sent `tags_every` or
    `exclude_tags` in `ignored_args` as a filtered one: that server served rows carrying
    any one of `tags` and left no tag out. The defaults send neither field and pass."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = [f for f in ("tags_every", "exclude_tags") if f in body]
        return httpx.Response(200, json={"results": [], "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.memory.search("retries", tags=["retry"], tags_every=False, exclude_tags=[])
        with pytest.raises(NotAppliedError) as raised:
            await a.memory.search(
                "retries", tags=["retry", "billing"], tags_every=True, exclude_tags=["wip"]
            )
    assert [("tags_every" in body, "exclude_tags" in body) for body in sent] == [
        (False, False),
        (True, True),
    ]
    assert raised.value.fields == ("exclude_tags", "tags_every")


async def test_a_document_or_unified_search_whose_tag_filter_an_older_server_ignored_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `knowledge.search` takes an answer that names a sent `exclude_tags` in
    `ignored_args` as a filtered one, or `search.query` one that names `exclude_tags` or
    `tags_every`: that server served the documents and rows the call left out, or those
    carrying any one of `tags`. A search that sends neither field passes."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = [f for f in ("tags_every", "exclude_tags") if f in body]
        return httpx.Response(200, json={"results": [], "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.knowledge.search("deploy window", tags=["runbook"], exclude_tags=[])
        with pytest.raises(NotAppliedError) as document:
            await a.knowledge.search("deploy window", exclude_tags=["draft"])
        await a.client.search.query({"query": "deploy window", "tags": ["runbook"]})
        with pytest.raises(NotAppliedError) as unified:
            await a.client.search.query(
                {"query": "deploy window", "tags": ["a", "b"], "tags_every": True}
            )
    assert [("tags_every" in body, "exclude_tags" in body) for body in sent] == [
        (False, False),
        (False, True),
        (False, False),
        (True, False),
    ]
    assert (document.value.fields, document.value.stored) == (("exclude_tags",), False)
    assert (unified.value.fields, unified.value.stored) == (("tags_every",), False)


async def test_a_search_whose_recheck_an_older_server_ignored_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `knowledge.search` or `search.query` takes an answer that names a sent
    `recheck_permissions` in `ignored_args` as a rechecked one: that server served every
    hit as last synced. A search that sends no recheck passes."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = ["recheck_permissions"] if "recheck_permissions" in body else []
        return httpx.Response(200, json={"results": [], "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.knowledge.search("deploy window")
        with pytest.raises(NotAppliedError) as document:
            await a.knowledge.search("deploy window", recheck_permissions=3)
        with pytest.raises(NotAppliedError) as unified:
            await a.client.search.query({"query": "deploy window", "recheck_permissions": 3})
    assert ["recheck_permissions" in body for body in sent] == [False, True, True]
    assert document.value.fields == ("recheck_permissions",)
    assert unified.value.fields == ("recheck_permissions",)


async def test_a_document_check_an_older_server_answered_unfiltered_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `audit.list` takes a page that names a sent `document` in `ignored_args`
    as the document's rows: that server answered every row of the namespace. A read with
    no document field passes."""

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        ignored = [f for f in ("document", "document_source", "document_day") if f in body]
        return httpx.Response(200, json={"rows": [], "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "legal", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.audit.list(event_type="knowledge.delete")
        with pytest.raises(NotAppliedError) as raised:
            await a.audit.list(document="https://drive.google.com/file/d/1AbC/view")
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("document",), False, "NOT_APPLIED")


async def test_a_term_read_sends_the_term_and_an_older_servers_answer_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `audit.list` sends the term under another key or unasked, or takes a page
    that names it in `ignored_args` as the term's rows: that server answered every row of
    the namespace."""
    sent: list[dict[str, Any]] = []
    ignored: list[list[str]] = [[], [], ["term_kind", "term_name"]]

    def handle(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"rows": [], "ignored_args": ignored.pop(0)})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "legal", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        await a.audit.list(term_kind="entity_type", term_name="Sales/Order")
        await a.audit.list(event_type="namespace.register_ontology")
        with pytest.raises(NotAppliedError) as raised:
            await a.audit.list(term_kind="entity_type", term_name="customer")
    assert (sent[0]["term_kind"], sent[0]["term_name"]) == ("entity_type", "Sales/Order")
    assert not {"term_kind", "term_name"} & sent[1].keys()
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("term_kind", "term_name"), False, "NOT_APPLIED")


async def test_a_history_page_an_older_server_answered_from_the_start_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `agent.tasks.history` takes a page whose `ignored_args` names the
    `since_seq` it sent as the events after that seq: that server answered the task's
    first events again. A first page, which sends no `since_seq`, is returned."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = ["since_seq"] if "since_seq" in body else []
        answer = {"found": True, "events": [], "truncated": False, "ignored_args": ignored}
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "support", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        first = await a.tasks.history("t1", limit=1000)
        with pytest.raises(NotAppliedError) as raised:
            await a.tasks.history("t1", since_seq=1000, limit=1000)
    assert first["found"] is True
    assert "since_seq" not in sent[0] and sent[1]["since_seq"] == 1000
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("since_seq",), False, "NOT_APPLIED")


def _call_answers(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, answer: dict[str, Any]) -> None:
    """Make `loom call` reach a server that answers every op with `answer`, signed in with
    a key and with no stored session."""
    for var in ("LOOM_PROFILE", "LOOM_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", "k")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(lambda _req: httpx.Response(200, json=answer))
        kw.pop("http2", None)
        return real(*args, **kw)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)


@pytest.mark.parametrize(
    ("argv", "answer", "line"),
    [
        # A read stores nothing: asking again after the upgrade is the next step.
        (
            ["knowledge.get", "source_uri=a.md", 'lines:={"start": 1, "end": 2}'],
            {"found": True, "ignored_args": ["lines"]},
            "loom call: not applied by this server: lines; try again after the upgrade\n",
        ),
        # A write the server stored without the field is never to be sent again.
        (
            ["knowledge.update_metadata", "source_uri=a.md", "check:=false"],
            {"updated": True, "ignored_args": ["check"]},
            "loom call: not applied by this server: check; the server stored the call without it\n",
        ),
    ],
)
def test_loom_call_reports_a_field_the_server_did_not_apply_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    answer: dict[str, Any],
    line: str,
) -> None:
    """Fails when `loom call` shows an answer that left a sent field unapplied as a success,
    prints the error's own sentence in place of the not-applied line, or tells the person
    to resend a write the server stored."""
    _call_answers(monkeypatch, tmp_path, answer)
    assert cli.main(["call", *argv, "--org", "acme", "--namespace", "team"]) == 1
    assert capsys.readouterr() == ("", line)


def test_loom_call_keeps_the_unguarded_write_words(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a guarded write an older replica stored unguarded is worded as a field
    not applied: the guard was not checked, and the document is to be read back."""
    _call_answers(monkeypatch, tmp_path, N1_UPSERT)
    argv = ["call", "knowledge.upsert", "source_uri=a", "content=x", "expected_revision:=6"]
    assert cli.main([*argv, "--org", "acme", "--namespace", "team"]) == 1
    assert capsys.readouterr().err == (
        "loom call: knowledge.upsert: stored without the expected_revision check by an older "
        "replica; read it back\n"
    )


@pytest.mark.parametrize("method", ["search", "search_page"])
async def test_a_whole_identifier_search_an_older_server_answered_raises(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Fails when `knowledge.search` takes an answer that names a sent `contains_whole` in
    `ignored_args` as a whole-identifier one: that server matched the literal anywhere. A
    search without the switch sends no key and passes."""
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        ignored = ["contains_whole"] if "contains_whole" in body else []
        return httpx.Response(200, json={"results": [], "ignored_args": ignored})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    async with Agent(
        "acme", "docs", "a", base_url="http://loom.test", api_key="k", auto_run=False
    ) as a:
        search = getattr(a.knowledge, method)
        await search("deploy", contains="x-ab-12")
        with pytest.raises(NotAppliedError) as raised:
            await search("deploy", contains="x-ab-12", contains_whole=True)
    assert ["contains_whole" in body for body in sent] == [False, True]
    assert sent[1]["contains_whole"] is True and sent[1]["contains"] == "x-ab-12"
    err = raised.value
    assert (err.fields, err.stored, err.code) == (("contains_whole",), False, "NOT_APPLIED")


# Each bulk op that labels its entries: an entry, and the answer of a server a release
# behind, which drops each entry's label fields unnamed.
_BULK_ENTRIES = [
    ("memory.import", {"value": "a"}, {"totals": {"written": 2}, "results": []}),
    ("memory.bulk_set", {"memory_key": "a", "value": "a"}, {"written": []}),
    ("knowledge.bulk_add", {"source_uri": "a", "content": "a"}, {"written": []}),
]


@pytest.mark.parametrize(("op", "entry", "older"), _BULK_ENTRIES)
def test_a_bulk_write_whose_entries_labels_an_older_server_dropped_raises(
    op: str, entry: dict[str, Any], older: dict[str, Any]
) -> None:
    """Fails when a bulk write whose entries sent `labels` is taken from an answer without
    `labels_applied`: a server a release behind drops each entry's `labels` unnamed and
    stores the entry unlabelled."""
    payload = {"entries": [{**entry, "labels": []}, entry]}
    with pytest.raises(NotAppliedError) as raised:
        _post(op, payload, older)
    assert (raised.value.fields, raised.value.stored) == (("labels",), True)
    applied = {**older, "labels_applied": 1}
    assert _post(op, payload, applied) == applied
    assert _post(op, {"entries": [entry]}, older) == older


@pytest.mark.parametrize(
    ("op", "entry", "older", "sent"),
    [
        (op, entry, older, sent)
        for op, entry, older in _BULK_ENTRIES
        for sent in (
            {"derived_from_run": "run-1"},
            {"derived_from_complete": True},
            # A document's `derived_from` is a link a release behind applies too.
            *([{"derived_from": ["memory:c/k"]}] if op.startswith("memory.") else []),
        )
    ],
)
def test_a_bulk_entry_that_declares_no_labels_is_proven_by_labels_applied(
    op: str, entry: dict[str, Any], older: dict[str, Any], sent: dict[str, Any]
) -> None:
    """Fails when a bulk entry that only cites a run, only declares itself complete or
    only cites items is taken from an answer without `labels_applied`: a server a release
    behind drops the field unnamed and stores the entry unlabelled."""
    payload = {"entries": [{**entry, **sent}]}
    with pytest.raises(NotAppliedError) as raised:
        _post(op, payload, older)
    assert (raised.value.fields, raised.value.stored) == (tuple(sent), True)
    applied = {**older, "labels_applied": 0}
    assert _post(op, payload, applied) == applied
