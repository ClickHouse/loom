"""Each row of the surface census (`tests/unit/new_op_roles.json`) refuses a caller below
its role and a caller outside its scope, against a server that requires a bearer.

The caller below the role holds the next role down on the row's scope; an op a viewer may
call has none. The caller outside the scope holds the op's own role where the scope does
not reach: another namespace of the org (`namespace`), another org (`org`), no bearer at
all (`deployment`), or a person's token where a worker subject's claim is asked for
(`worker`) or a bot's own token (`bot`). Each answers `_REFUSAL[...]`, unless
`_REFUSES_AS` names the op with the answer it gives and why. A row addressed only by an
org-wide id is asked, whatever its scope, by a token of the org on namespace B at the
row's own role, which the gate admits: it answers that caller for a real row of namespace
A as it answers a random id, below 500 and with the same status, code and answer, but for
the ids the caller sent, echoed in a field or named in a message (`answer_but_ids`); the
row's own admin, or the person `_HOLDERS` names, is then answered by it, so the row the caller was
asked about is there. An op only a person's own sign-in session calls (`_SESSION_ONLY`) is asked by
sessions, and one that answers a person only for their own row by the person who holds it
(`_HOLDERS`).

Bodies are built from each op's input model (`tests/integration/_payloads.py`), with the
fields `_PAYLOADS` gives and those `_NAMESPACED` builds from the namespace; a body the
server refuses as invalid fails the case, since validation runs before the gate and would
hide it. Every call is in a fresh org, purged after the session, so a write a gate failed
to refuse lands nowhere else.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.observed import NOTICE_VERSION
from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource
from server.knowledge.store import presenters
from server.knowledge.store import sources as source_store
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.integration import _mirrored_copy
from tests.integration._answer_fixtures import finished_answer, label_of, seed_answer, seed_rows
from tests.integration._audience_world import person_accounts
from tests.integration._eventually import acl_change_adopted
from tests.integration._in_process import run
from tests.integration._mirrored_copy import MirroredCopy
from tests.integration._payloads import (
    _post,
    _synth_payload,
    answer_but_ids,
    phantom_seed,
)
from tests.integration._resources import (
    auth_on_sync,
    ch_client_from_env,
    grant_row,
    grant_rows,
    unique_org,
)

ROOT = Path(__file__).resolve().parents[2]
ROWS: list[dict[str, Any]] = json.loads((ROOT / "tests/unit/new_op_roles.json").read_text())

# The answer each kind of caller gets, unless the op is in `_REFUSES_AS`.
_REFUSAL: dict[str, tuple[int, str]] = {
    "below": (403, gates.ROLE_REFUSAL_CODE),
    "namespace": (403, gates.ROLE_REFUSAL_CODE),
    "org": (403, gates.ROLE_REFUSAL_CODE),
    "deployment": (401, "AUTH_INVALID"),
    "worker": (409, "CLAIM_LOST"),
    # A person's token on an op only a bot's own token calls.
    "bot": (403, gates.ROLE_REFUSAL_CODE),
}
# Op → (status, code, the check of the answer, why), for an op whose outside caller is
# answered another way.
_REFUSES_AS: dict[str, tuple[int, str, Callable[[dict[str, Any]], bool], str]] = {
    "knowledge.source.worker.claim": (
        200,
        "",
        lambda answer: answer.get("status") == "none",
        "a claim is answered by assignment: anyone but its assigned worker is answered as for "
        "none, a source it names included",
    ),
    "live.query": (
        200,
        "",
        lambda answer: (
            [(c.get("status"), c.get("reason")) for c in answer["calls"]]
            == [("not_found", "unknown_operation")]
        ),
        "each call names its own namespace: one in a namespace the caller cannot read is "
        "answered as an operation that does not exist is",
    ),
}
# Who labelled the answer `_answer_run` seeds.
_LABELER = "labeler@example.com"
# Who presents to the observed source `_presented_source` seeds.
_PRESENTER = "presenter@example.com"
# The ops only a person's own primary sign-in session calls: any other token is refused
# before a row is read, so the callers `_answers_as_missing` asks are sessions. A person
# presents their own connected account from their own sign-in session alone, and a kept
# memory is a person's.
_SESSION_ONLY: frozenset[str] = frozenset(
    {"knowledge.source.presenter_set", "memory.publish_decline", "memory.publish_request"}
)
# Whom a kept memory is kept for, and whom its publication request asks.
_ASKER, _HOLDER = "census-asker", "census-holder"
# Op → the subject of the person who holds the row its seed writes, for an op that answers
# a person only for their own row: the holder `_answers_as_missing` asks is that person.
_HOLDERS: dict[str, str] = {
    "knowledge.source.presenter_set": _PRESENTER,
    "memory.publish_decline": _HOLDER,
    "memory.publish_request": _ASKER,
}
# Op → the fields that make the body built from its input model one the op accepts: a list
# the model wants filled, a field with a pattern, or a field the builder leaves out.
_PAYLOADS: dict[str, dict[str, Any]] = {
    # An answer's run id, which the builder's `run-canary` is not.
    "assistant.feedback.close": {"run_id": f"assistant-{'0' * 32}", "labeler": _LABELER},
    "assistant.feedback.list": {"run_id": ""},
    "assistant.feedback.submit": {"run_id": f"assistant-{'0' * 32}"},
    "code.repo.remove_all": {"namespaces": ["canary"]},
    "compliance.export": {"since": "2026-01-01T00:00:00Z", "until": "2026-01-02T00:00:00Z"},
    "cost.summary": {"from_date": "2026-01-01", "to_date": "2026-01-02"},
    # A group's id as its grants name it, and an expiry ahead of now.
    "delegation.admin_consent.set": {
        "bot": "canary",
        "group": "eng",
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
    },
    "delegation.consent_link": {
        "platform_user_hint": "p@example.com",
        "return_url": "https://bot.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    },
    # A consent id is 32 hex characters.
    "delegation.revoke": {"consent_id": "0" * 32},
    # A dry run, the op's default, of the rows a run wrote.
    "governance.declassify": {"run": "canary", "drop_namespaces": ["canary"]},
    "identity.members_in": {"group": "group:eng", "persons": ["p@example.com"]},
    "instance.export": {"orgs": ["canary"]},
    "knowledge.bulk_add": {"entries": [{"content": "canary", "source_uri": "doc://canary"}]},
    "knowledge.composite.approve": {"digest": "a" * 64},
    # A composite holds one part at least.
    "knowledge.composite.set": {
        "parts": [{"id": "canary", "kind": "search", "request": {"query": "canary"}}]
    },
    # A fresh id: the role gate refuses a writer before any job is read.
    "knowledge.ingest_retry": {"ingestion_id": str(uuid.uuid4())},
    # The builder's `label` is no audit label; a read of the audit's status sends none.
    "knowledge.links.audit": {"label": None},
    # A finding is a record's address: `record:<namespace>/<schema>/<key>`.
    "knowledge.links.confirm": {"finding": "record:canary/canary/canary"},
    "knowledge.query": {"datasets": [{"source_uri": "doc://canary.csv", "dataset_id": "canary"}]},
    "knowledge.query_history.add": {"databases": ["canary"]},
    "knowledge.reports.request_removal": {
        "target": {"source_uri": "doc://canary"},
        "remove_what": "item",
    },
    # A dry run the mode check accepts; the gate refuses it before the handler reads the id.
    "knowledge.source.import_archive": {
        "name": "chat",
        "dry_run": True,
        "upload_ids": [str(uuid.uuid4())],
    },
    # A dry run, the op's default; the gate refuses it before the handler reads a source.
    "knowledge.source.consolidate": {
        "survivor": {"namespace": "canary", "name": "canary"},
        "retiring": [{"namespace": "canary", "name": "canary"}],
    },
    "knowledge.source.locate": {"entries": ["doc://canary"]},
    # A stop, which needs no notice and no connected account; `_SEEDS` names a real source.
    "knowledge.source.presenter_set": {"source_id": str(uuid.uuid4()), "present": False},
    "knowledge.source.worker.claim": {"readers": ["canary"], "profile_digests": ["a" * 64]},
    "knowledge.source.worker.put": {
        "text_sha256": "a" * 64,
        "mime_type": "text/plain",
        "payload": "canary",
    },
    # A batch holds one document at least.
    "knowledge.source.worker.put_batch": {
        "entries": [
            {
                "document_id": "canary",
                "revision": "1",
                "title": "canary",
                "text_sha256": "a" * 64,
                "mime_type": "text/plain",
                "payload": "canary",
            }
        ]
    },
    "knowledge.source.worker_assign": {"selection": "listed", "items": [{"id": "canary"}]},
    # A draw names no task: it makes one.
    "knowledge.suites.decision_sample": {"action": "draw", "task_id": ""},
    # The synthesised operation is an op name, which no catalogue operation's pattern takes.
    "live.catalogue.confirm": {"source_name": "canary", "operation": "accounts"},
    "live.source.approve": {"digest": "a" * 64},
    # A value takes any JSON, which the builder does not fill.
    "memory.set": {"agent": "a", "memory_key": "canary", "value": "canary"},
    "memory_schema.register": {"fields": [{"name": "canary"}]},
    # The builder's `entity` is an entity's name; an entity type's spec is an object.
    "namespace.register_ontology": {"entity": {"key_pattern": "canary-[0-9]+"}},
    "tracker.source.add": {"namespaces": [{"namespace": "qa-canary"}]},
}
# Op → the fields of its body that name the namespace the body points at, for an op whose
# input model has no namespace field.
_NAMESPACED: dict[str, Callable[[str], dict[str, Any]]] = {
    # A call addresses `<namespace>/<live source>/<operation>`.
    "live.query": lambda namespace: {"calls": [{"op": f"{namespace}/canary/canary"}]},
    # Only a dry run may leave the target out, which the builder does not fill.
    "memory.publish_request": lambda namespace: {"target": namespace},
}


@dataclass(frozen=True)
class Ctx:
    """The org the census calls in, its two namespaces, the token minter and namespace
    A's mirrored copy."""

    base: str
    org: str
    ns_a: str
    ns_b: str
    mint: Callable[..., str]
    ch_client: Any
    copy: MirroredCopy

    def token(
        self,
        role: str,
        *,
        namespaces: list[str],
        org: str = "",
        person: bool = False,
        session: bool = False,
        subject: str = "",
    ) -> str:
        """A service token, a person's (`person`), or a person's own primary sign-in
        session (`session`), of `subject` or a fresh one."""
        claims: dict[str, Any] = (
            {"session_id": f"s-{uuid.uuid4().hex[:8]}", "first_party": True} if session else {}
        )
        return self.mint(
            org=org or self.org,
            namespaces=namespaces,
            roles=[role],
            subject=subject or f"census-{role}-{uuid.uuid4().hex[:6]}",
            is_service_account=not (person or session),
            **claims,
        )


def _erasure_of_a_session(ctx: Ctx) -> dict[str, Any]:
    """An erasure of one session of namespace A, asked by its admin."""
    admin = ctx.token("admin", namespaces=[ctx.ns_a], person=True)
    scope = json.dumps({"namespace": ctx.ns_a, "session_id": f"s-{uuid.uuid4().hex[:8]}"})
    body = {"org": ctx.org, "scope_type": "session", "scope_value": scope, "requester": "census"}
    r = _post(ctx.base, admin, "erasure.request", body)
    assert r.status_code == 200, r.text
    return {"erasure_id": r.json()["erasure_id"]}


def _answer_run(ctx: Ctx) -> dict[str, Any]:
    """The run of an answer a person asked in namespace A, with a label of the labeler the
    census names."""
    answer = finished_answer(ctx.org, ctx.ns_a)
    row = seed_answer(ctx.ch_client, answer, asker="asker@example.com")
    seed_rows(ctx.ch_client, [label_of(row, _LABELER, "wrong", note="canary")])
    return {"run_id": answer.run_id}


def _decision_of_a(ctx: Ctx) -> dict[str, Any]:
    """A decision of namespace A an agent recorded, and the content hash a confirm of it
    names: the census body's action, which its admin may take."""
    writer = ctx.token("writer", namespaces=[ctx.ns_a])
    ident = {"org": ctx.org, "namespace": ctx.ns_a, "agent": "a"}
    scenario = f"census {uuid.uuid4().hex[:8]}"
    body = {**ident, "category": "census", "scenario": scenario, "reasoning": scenario}
    r = _post(ctx.base, writer, "decision.record", {**body, "outcome": "held"})
    assert r.status_code == 200, r.text
    got = _post(ctx.base, writer, "memory.get", {**ident, "memory_key": r.json()["memory_key"]})
    assert got.status_code == 200, got.text
    row = got.json()
    return {"memory_id": row["memory_id"], "if_match_sha256": row["content_sha256"]}


def _memory_of_a(ctx: Ctx) -> dict[str, Any]:
    """A memory of namespace A, written by its admin."""
    admin = ctx.token("admin", namespaces=[ctx.ns_a], person=True)
    key = f"census-{uuid.uuid4().hex[:8]}"
    body = {"org": ctx.org, "namespace": ctx.ns_a, "agent": "a", "memory_key": key, "value": key}
    r = _post(ctx.base, admin, "memory.set", body)
    assert r.status_code == 200, r.text
    return {"memory_id": r.json()["memory_id"]}


def _kept_memory(ctx: Ctx) -> dict[str, Any]:
    """A memory of namespace A kept for the asker, who wrote it after reading the mirrored
    copy (`census_copy`)."""
    asker = ctx.token("writer", namespaces=[ctx.ns_a], person=True, session=True, subject=_ASKER)
    scope = {"org": ctx.org, "namespace": ctx.ns_a}
    read = _post(ctx.base, asker, "knowledge.get", {**scope, "source_uri": ctx.copy.public_uri})
    assert read.status_code == 200 and ctx.copy.content in read.text, read.text
    body = {**scope, "agent": "a", "memory_key": f"census-{uuid.uuid4().hex[:8]}"}
    body |= {"value": "The east door stays shut.", "per_item_outcome": "kept"}
    r = _post(ctx.base, asker, "memory.set", {**body, "wait_for_verdict": True})
    assert r.status_code == 200 and r.json()["withheld"]["kept_in"], r.text
    # Another worker reads the row once it has the label set the write stored.
    acl_change_adopted()
    return {"memory_id": r.json()["memory_id"]}


def _open_publication_request(ctx: Ctx) -> dict[str, Any]:
    """The asker's open request that the holder publish a kept memory to namespace A."""
    asker = ctx.token("writer", namespaces=[ctx.ns_a], person=True, session=True, subject=_ASKER)
    body = {"org": ctx.org, "target": ctx.ns_a, **_kept_memory(ctx)}
    r = _post(ctx.base, asker, "memory.publish_request", body)
    assert r.status_code == 200 and r.json()["requested"] is True, r.text
    return {"request_id": r.json()["request"]["request_id"]}


def _presented_source(ctx: Ctx) -> dict[str, Any]:
    """An observed source of namespace A, and `_PRESENTER`'s presenter row on it."""
    source_id = str(uuid.uuid4())
    source = KnowledgeSource(
        org=ctx.org,
        namespace=ctx.ns_a,
        name=f"wiki-{source_id[:8]}",
        kind="notion",
        source_id=source_id,
        access=OBSERVED_ACCESS,
    )
    row = presenters.presenter_row(
        ctx.org,
        ctx.ns_a,
        source_id,
        _PRESENTER,
        connection_id="conn-census",
        consented_at=datetime.now(UTC),
        notice_version=NOTICE_VERSION,
        version=1,
    )

    async def seed() -> None:
        await source_store.insert_source(source)
        await presenters.write([row])

    run(seed)
    return {"source_id": source_id}


# Op → a body naming a real row of namespace A, for a row addressed only by an org-wide id.
_SEEDS: dict[str, Callable[[Ctx], dict[str, Any]]] = {
    "assistant.feedback.close": _answer_run,
    "assistant.feedback.submit": _answer_run,
    "decision.review": _decision_of_a,
    "erasure.status": _erasure_of_a_session,
    "memory.get_by_id": _memory_of_a,
    "memory.publish_decline": _open_publication_request,
    "memory.publish_request": _kept_memory,
    "memory.update_by_id": _memory_of_a,
    "knowledge.source.presenter_set": _presented_source,
}


def _unused(row_id: str) -> str:
    """An id no row holds, of the shape `row_id` has: an answer's run id, or a UUID."""
    fresh = uuid.uuid4()
    return f"assistant-{fresh.hex}" if row_id.startswith("assistant-") else str(fresh)


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """The census checks refusals: a server that admits a call with no bearer refuses
    nothing, so the file skips there (the numbered integration parts run with auth off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


@pytest.fixture(scope="module")
def census_org() -> tuple[str, str, str]:
    """One fresh org for the module's calls, and its two namespaces."""
    suffix = uuid.uuid4().hex[:6]
    return unique_org("op-roles"), f"roles-a-{suffix}", f"roles-b-{suffix}"


@pytest.fixture(scope="module")
def census_copy(census_org: tuple[str, str, str]) -> MirroredCopy:
    """A mirrored copy in namespace A that the asker and the holder of a publication
    request read, the holder an admin of A who could publish what is drawn from it. Seeded
    before any call names the namespace, so no worker holds its mirrors as none."""
    org, ns_a, _ = census_org
    with closing(ch_client_from_env(settings={"async_insert": 0})) as ch:
        person_accounts(ch, org, _HOLDER)
    text = f"the census note {uuid.uuid4().hex} names the east door"
    access = AccessList(owner=_ASKER, emails=(f"{_HOLDER}@example.com",))
    # A reader of A the list leaves out, for whom a write drawn from the copy is kept.
    roles = {_ASKER: "writer", _HOLDER: "admin", "census-reader": "viewer"}
    grants = [grant_row(org, ns_a, who, role) for who, role in roles.items()]

    async def seed() -> MirroredCopy:
        copy = await _mirrored_copy.install(org, ns_a, text, access, embed=text)
        await grant_rows(get_client(), grants)
        return copy

    return run(seed)


@pytest.fixture
def ctx(
    control_plane_url: str,
    census_org: tuple[str, str, str],
    census_copy: MirroredCopy,
    mint_test_token: Callable[..., str],
    ch_client: Any,
) -> Ctx:
    """The module's org and namespaces, with the suite's minter of tokens the server trusts."""
    return Ctx(control_plane_url, *census_org, mint_test_token, ch_client, census_copy)


def census_body(org: str, namespace: str, op: str) -> dict[str, Any]:
    """The body built from the op's input model, pointing at `namespace`, with `_PAYLOADS`
    and `_NAMESPACED`. `tests/unit/test_new_op_roles.py` holds that each row's body is one
    its op accepts."""
    model = OPERATIONS_BY_NAME[op].input_model
    built = _synth_payload(model, seed=phantom_seed(org, namespace), namespace=namespace)
    assert built is not None or op in _PAYLOADS, f"{op}: no body is built; add it to _PAYLOADS"
    named = _NAMESPACED[op](namespace) if op in _NAMESPACED else {}
    return {**(built or {"org": org, "namespace": namespace}), **_PAYLOADS.get(op, {}), **named}


def _body(ctx: Ctx, op: str) -> dict[str, Any]:
    """The census body of `op`, pointing at namespace A."""
    return census_body(ctx.org, ctx.ns_a, op)


def _answer(r: httpx.Response) -> tuple[int, str]:
    try:
        detail = r.json().get("detail")
    except ValueError:
        detail = None
    return r.status_code, str(detail.get("code", "")) if isinstance(detail, dict) else ""


def _send(ctx: Ctx, token: str | None, op: str, body: dict[str, Any]) -> httpx.Response:
    if token is not None:
        return _post(ctx.base, token, op, body)
    with httpx.Client(base_url=ctx.base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body)


def _checked(op: str, caller: str, r: httpx.Response) -> tuple[int, str]:
    """The answer, failed at once when the body, not the gate, was refused."""
    assert r.status_code != 422, f"{op} ({caller}): the body was refused; fix it in _PAYLOADS"
    return _answer(r)


def _below(ctx: Ctx, row: dict[str, Any]) -> str | None:
    """A token one role below the row's, on its scope; None for an op a viewer calls."""
    role = Role[row["required_role"].upper()]
    if role == Role.VIEWER:
        return None
    lower = max(r for r in Role if r < role).name.lower()
    every = row["scope"] in ("org", "deployment")
    return ctx.token(lower, namespaces=["*"] if every else [ctx.ns_a])


def _answers_as_missing(ctx: Ctx, row: dict[str, Any], body: dict[str, Any]) -> None:
    """A token of the org on namespace B, at the row's role, passes the gate of an op an
    org-wide id alone addresses; the handler answers it for a real row of namespace A as for
    a random id, and with no error of its own. An admin of namespace A, or the row's holder
    (`_HOLDERS`), is then answered for the real row otherwise than for the random id, which
    proves it is there to be hidden."""
    op = row["op"]
    assert op in _SEEDS, f"{op}: add the body naming a real row to _SEEDS"
    session = op in _SESSION_ONLY
    token = ctx.token(row["required_role"], namespaces=[ctx.ns_b], session=session)
    seeded = _SEEDS[op](ctx)
    real = {**body, **seeded}
    unused = {k: _unused(v) for k, v in seeded.items()}
    random = {**real, **unused}
    seen, missing = _send(ctx, token, op, real), _send(ctx, token, op, random)
    answer = _checked(op, "namespace", missing)
    assert answer[0] < 500 and answer != _REFUSAL["namespace"], (op, missing.text[:300])
    assert _checked(op, "namespace", seen) == answer, op
    assert answer_but_ids(seen, seeded) == answer_but_ids(missing, unused), op
    holder = ctx.token(
        "admin", namespaces=[ctx.ns_a], person=True, session=session, subject=_HOLDERS.get(op, "")
    )
    absent, held = _send(ctx, holder, op, random), _send(ctx, holder, op, real)
    assert _checked(op, "holder", held)[0] == 200, (op, held.text[:300])
    # Its own answer for the random id: the two callers' answers may differ by namespace.
    assert answer_but_ids(held, seeded) != answer_but_ids(absent, unused), op


def _outside(ctx: Ctx, row: dict[str, Any]) -> tuple[str, str | None]:
    """The scope's outside caller, at the row's own role: (its `_REFUSAL` key, its token)."""
    role, scope = row["required_role"], row["scope"]
    if scope == "namespace":
        return scope, ctx.token(role, namespaces=[ctx.ns_b])
    if scope == "org":
        return scope, ctx.token(role, namespaces=["*"], org=unique_org("op-roles-other"))
    if scope == "deployment":
        return scope, None
    if scope in ("worker", "bot"):
        return scope, ctx.token(role, namespaces=[ctx.ns_a], person=True)
    pytest.fail(f"{row['op']}: add the refusal a {scope} row's outside caller gets to _REFUSAL")


@pytest.mark.parametrize("row", ROWS, ids=[row["op"] for row in ROWS])
def test_a_caller_below_the_role_or_outside_the_scope_is_refused(
    ctx: Ctx, row: dict[str, Any]
) -> None:
    op = row["op"]
    body = _body(ctx, op)
    below = _below(ctx, row)
    if below is not None:
        assert _checked(op, "below", _send(ctx, below, op, body)) == _REFUSAL["below"], op
    if row["id_addressed"]:
        _answers_as_missing(ctx, row, body)
        return
    caller, token = _outside(ctx, row)
    r = _send(ctx, token, op, body)
    if op in _REFUSES_AS:
        status, code, check, _why = _REFUSES_AS[op]
        assert _checked(op, caller, r) == (status, code), op
        assert check(r.json()), (op, r.text[:300])
        return
    assert _checked(op, caller, r) == _REFUSAL[caller], op
