"""Who may read a copy a worker uploaded with an access list, over HTTP against a server
that requires sign-in.

`fake_worker` drives a source worker's turn op by op. `leak_probe` assigns a mirrored
source and uploads one document whose list names only the person `READER`, with a fresh
word in its text and title, beside a control org whose mirror holds nothing.
`assert_invisible` then reads the namespace as each other principal through every read
that could show the copy, and checks that no answer names the word, the title, either
address of the copy or its mirror mark outside an echo of what the call sent, and that
every count, the assistant's model input among them, equals the same call against an
identical org that holds no copy, but for the memory search's time-bound notes
(`_TIMED_OUT`); an ask whose model inputs alone differ is asked again (`_ASKS`) and its last
pair compared.

`OrgCaller` calls the server as the holder of a token of one org, over HTTP and through
MCP. `signed_mirror` installs a mirrored copy whose list names one person in a fresh org,
and calls the server as people of that org.

`sso_account` and `sso_group` store a person and a group as single sign-on provisions
them, on the stores of the server in this process; `bot_exchange_token` mints a token as
the bot exchange mints one."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import register_rows, seed_namespaces, unique_org
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    POLL,
    _assign_notes,
    _post,
    _upload,
)

WORKER = "sa:fleet:scout"
SOURCE = "notes"


@dataclass(frozen=True)
class Principal:
    """A person with `roles` on the probe's namespace and the verified email
    `<name>@example.com`; `foreign` holds the roles in another org instead. With `bot`,
    the registered bot `sa:<name>` reading on its own token, which no email names."""

    name: str
    roles: tuple[str, ...] = ("viewer",)
    foreign: bool = False
    bot: bool = False

    @property
    def email(self) -> str:
        return f"{self.name}@example.com"


READER = Principal("ana")


def previous_build(client: str) -> str:
    """The `X-Loom-SDK` value of `client`'s build in the release already out
    (`tests/fixtures/previous_release.json`): what that release's SDK and `loom` CLI send
    (its plugins send none), which reads as an earlier client's."""
    fixture = Path(__file__).resolve().parents[2] / "fixtures" / "previous_release.json"
    return f"{client}/{json.loads(fixture.read_text())['clients'][client]}"


def release_build(client: str) -> str:
    """The `X-Loom-SDK` value of `client`'s build in the release that serves the per-item
    read defaults: its entry in `client_build.PER_ITEM_RELEASE`. The Python and TypeScript
    SDKs carry the server's version, which only the release pull request sets, so a build
    of this tree still names the release already out and is served as an earlier one."""
    from server.core.client_build import PER_ITEM_RELEASE

    return f"{client}/{PER_ITEM_RELEASE[client]}"


_PREVIOUS_RELEASE = Path(__file__).resolve().parents[2] / "fixtures" / "previous_release.json"


def previous_build(client: str) -> str:
    """The `X-Loom-SDK` value of `client`'s build in the release already out
    (`tests/fixtures/previous_release.json`), for a case that sends its requests as that
    release's client does."""
    return f"{client}/{json.loads(_PREVIOUS_RELEASE.read_text())['clients'][client]}"


def expected_per_item(
    requested: object, items: str, rows: str, left_out: int | None
) -> dict[str, Any]:
    """The `include_per_item` entry of an answer that served `items` and `rows`, sent
    `requested`, and left out `left_out` the caller's check admits under no collection
    limit, as `_per_item_entry.per_item_entry` reads it over HTTP."""
    return {
        "field": "include_per_item",
        "requested": requested,
        "served": {"items": items, "rows": rows},
        "setting": None,
        "reason": "left_out",
        "left_out": left_out,
    }


@dataclass(frozen=True)
class OrgCaller:
    """Calls into `org` as the holder of a token, each answered 200 with the op's answer."""

    org: str
    client: httpx.AsyncClient

    def _body(self, fields: dict[str, Any]) -> dict[str, Any]:
        return {"org": self.org, **fields}

    async def http(
        self, token: str, op: str, headers: dict[str, str] | None = None, **fields: Any
    ) -> dict[str, Any]:
        """The op's answer over HTTP."""
        response = await self.client.post(
            f"/v1/{op}",
            json=self._body(fields),
            headers={"Authorization": "Bearer " + token, **(headers or {})},
        )
        assert response.status_code == 200, response.text[:400]
        return dict(response.json())

    async def mcp(self, token: str, op: str, **fields: Any) -> dict[str, Any]:
        """The op's answer as an MCP `loom_op` tool call."""
        response = await self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "loom_op",
                    "arguments": {"op": op, "arguments": self._body(fields)},
                },
            },
            headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        )
        assert response.status_code == 200, response.text[:400]
        result = response.json()["result"]
        assert result["isError"] is False, result
        return dict(result["structuredContent"])


# The namespace `signed_mirror` installs its copy in, and the person the copy's list names.
MIRROR_NAMESPACE = "team"
COPY_READER = "source-owner"


@dataclass(frozen=True)
class SignedMirror(OrgCaller):
    """An org whose namespace holds one mirrored copy that `COPY_READER` may read; its
    calls name that namespace and agent `reader` unless they name their own."""

    mint: Callable[..., str]

    def person(self, subject: str) -> str:
        """A signed-in person's viewer token for the namespace."""
        return self.mint(
            subject=subject,
            org=self.org,
            namespaces=[MIRROR_NAMESPACE],
            roles=["viewer"],
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )

    def _body(self, fields: dict[str, Any]) -> dict[str, Any]:
        return super()._body({"namespace": MIRROR_NAMESPACE, "agent": "reader", **fields})


@asynccontextmanager
async def signed_mirror(
    label: str, secret: str, mint: Callable[..., str]
) -> AsyncIterator[SignedMirror]:
    """A fresh org (`unique_org(label)`) whose mirror holds a copy of `secret` under a list
    that names `COPY_READER`, on the server at `LOOM_BASE_URL`, which must require sign-in;
    `mint` is the `mint_test_token` fixture. Skips without `LOOM_BASE_URL` or
    `LOOM_CH_HOST`."""
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("LOOM_BASE_URL not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.access_list import AccessList
    from server.settings import settings
    from tests.integration import _mirrored_copy

    assert settings.auth_actually_required(), "Run signed mirror HTTP cases in the auth-on profile"
    org = unique_org(label)
    ch = get_client()
    set_query_tag(f"test.{label}")
    try:
        await ch.connect()
        await _mirrored_copy.install(
            org, MIRROR_NAMESPACE, secret, AccessList(owner=COPY_READER), embed=secret
        )
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:
            yield SignedMirror(org, client, mint)
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()


def sso_user(email: str) -> str:
    """The provisioned user id the single sign-on account of `email` signs in as."""
    return "user:" + email.split("@")[0].replace(".", "")


async def sso_account(org: str, email: str) -> None:
    """A single sign-on account: its handle `sso_user(email)`, its verified email `email`."""
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": org,
        "namespace": f"home-{uuid.uuid4().hex[:6]}",
        "owner_email": sso_user(email),
        "contact_email": email,
        "password_hash": "",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(get_client(), [row])


async def sso_group(org: str, group: str, emails: Iterable[str]) -> None:
    """`group` (`group:<id>`) as single sign-on provisions it, its members the accounts of
    `emails`."""
    from server.identity.app import scim_groups

    group_id = group.removeprefix("group:")
    members = [sso_user(email) for email in emails]
    row = scim_groups.group_row(
        org, group_id, display_name=group_id, external_id="", members=members
    )
    await scim_groups._write(row, event="scim.group.create", actor="scim")


def bot_exchange_token(org: str, name: str, namespaces: list[str]) -> str:
    """A token as the bot exchange mints one for the bot `name` registered as a viewer of
    `namespaces`: its namespace roles and no other."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=f"sa:{name}",
        org=org,
        namespaces=namespaces,
        roles=[],
        ns_roles=dict.fromkeys(namespaces, "viewer"),
        ttl_seconds=600,
        is_service_account=True,
    )


def access(*emails: str, checked_at: datetime | None = None, **lists: Any) -> dict[str, Any]:
    """An access list naming `emails` (and any other entries in `lists`), read now or at
    `checked_at`."""
    at = checked_at or datetime.now(UTC)
    return {"emails": list(emails), **lists, "checked_at": at.isoformat()}


@dataclass
class FakeWorker:
    """The turn ops of a source worker for one claimed source, each one POST."""

    base: str
    token: str
    org: str
    namespace: str = HOME
    name: str = SOURCE
    turn: dict[str, Any] = field(default_factory=dict)
    seq: int = 0

    def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = _post(self.base, self.token, f"knowledge.source.worker.{op}", body)
        assert answer.status_code == 200, answer.text[:300]
        return dict(answer.json())

    def claim(self) -> dict[str, Any]:
        claimed = self.call("claim", {"org": self.org, **POLL})
        assert claimed["status"] == "claimed", claimed
        self.turn = {
            "org": self.org,
            "namespace": self.namespace,
            "name": self.name,
            "claim": claimed["claim"],
        }
        return claimed

    def put(
        self,
        document_id: str,
        text: str,
        *,
        access: dict[str, Any] | None = None,
        revision: str = "r1",
    ) -> dict[str, Any]:
        upload = _upload(document_id, text, revision=revision)
        return self.call("put", {**self.turn, **upload, "access": access})

    def stored(self) -> list[dict[str, Any]]:
        return list(self.call("stored", self.turn)["items"])

    def commit(self, counts: dict[str, int], *, done: bool = True) -> dict[str, Any]:
        self.seq += 1
        body = {**self.turn, "seq": self.seq, "done": done, "counts": counts}
        if done:
            body["listing"] = "complete"
        return self.call("commit", body)


def fake_worker(base: str, worker_token: str, org: str) -> FakeWorker:
    """The worker of `org`'s one assigned source, with its turn claimed."""
    worker = FakeWorker(base, worker_token, org)
    worker.claim()
    return worker


@dataclass
class Probe:
    """One uploaded copy whose list names only `READER`, in `org`, and `control`, an org
    assigned the same source whose worker uploaded nothing."""

    base: str
    mint: Callable[..., str]
    ch_client: Any
    org: str
    control: str
    word: str
    title: str
    address: str
    copy_uri: str
    worker: FakeWorker
    foreign: str
    request_id: str = ""
    namespace: str = HOME
    source: str = SOURCE
    _seeded: set[tuple[str, str]] = field(default_factory=set)

    def bearer(self, principal: Principal, org: str | None = None) -> str:
        """A signed-in session of `principal` in `org` (the probe's by default), or in
        the probe's other org when `principal.foreign` (`session`); a bot's own token
        when `principal.bot`."""
        org = self.foreign if principal.foreign else org or self.org
        if principal.bot:
            return self.mint(
                org=org,
                namespaces=[self.namespace],
                roles=list(principal.roles),
                subject=f"sa:{principal.name}",
                ttl_seconds=1800,
            )
        return session(
            self.mint,
            self.ch_client,
            principal,
            org=org,
            namespace=self.namespace,
            seeded=self._seeded,
        )

    def read(self, principal: Principal, op: str, body: dict[str, Any], *, org: str = "") -> Any:
        """`op` as `principal` on the namespace of `org` (the probe's by default)."""
        org = org or self.org
        return httpx.post(
            f"{self.base}/v1/{op}",
            json={"org": org, "namespace": self.namespace, **body},
            headers={
                "Authorization": f"Bearer {self.bearer(principal, org)}",
                "X-Loom-Session-Protection": "v1",
            },
            timeout=60,
        )


def session(
    mint: Callable[..., str],
    ch_client: Any,
    principal: Principal,
    *,
    org: str,
    namespace: str,
    seeded: set[tuple[str, str]] | None = None,
) -> str:
    """A signed-in session of `principal` in `org`, holding its roles on `namespace`, or
    on every namespace when `principal.foreign`. Its verified email is seeded where the
    reader's directory finds it, and its role as a grant, which the assistant reads
    before it answers for the person: once for each org and name `seeded` does not hold,
    which it then holds."""
    if seeded is None or (org, principal.name) not in seeded:
        seed_namespaces(
            ch_client,
            [
                {
                    "org": org,
                    "namespace": f"person-{principal.name}",
                    "owner_email": principal.name,
                    "contact_email": principal.email,
                    "password_hash": "",
                }
            ],
        )
        ch_client.insert(
            "loom.namespace_grants",
            [[org, namespace, principal.name, principal.roles[0], WORKER, 1]],
            column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
        )
        if seeded is not None:
            seeded.add((org, principal.name))
    return mint(
        org=org,
        namespaces=["*"] if principal.foreign else [namespace],
        roles=list(principal.roles),
        subject=principal.name,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        # The assistant refuses a token that ends before an answer may.
        ttl_seconds=1800,
    )


def leak_probe(
    base: str,
    mint: Callable[..., str],
    ch_client: Any,
    worker_source_org: Callable[[str], str],
    *,
    path: str = "worker",
    listed: dict[str, Any] | None = None,
    **assignment: Any,
) -> Probe:
    """A mirrored source assigned to a worker, which uploads one document whose list names
    only `READER` (or `listed`), beside a control org with the same source and no upload.
    `path` names how the copy arrives; a worker's upload is the only one. `assignment`
    adds to what both sources are assigned with."""
    from server.knowledge.domain.assigned_source import assigned_uri

    if path != "worker":
        raise ValueError(f"no probe path {path!r}")
    orgs = []
    # Labels of one length: an answer that counts its org's name counts the same in each.
    for label in ("leak-probe", "leak-blank"):
        org = worker_source_org(unique_org(label))
        _assign_notes(base, mint, ch_client, org, WORKER, HOME, access="mirrored", **assignment)
        orgs.append(org)
    org, control = orgs
    word = f"kelp{secrets.token_hex(5)}"
    document_id = f"probe-{word}"
    token = mint(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    worker = fake_worker(base, token, org)
    text = f"The {word} beacon marks the reef at the harbour mouth."
    put = worker.put(document_id, text, access=listed or access(READER.email))
    assert put["status"] == "stored", put
    control_worker = fake_worker(
        base, mint(org=control, namespaces=[HOME], roles=["writer"], subject=WORKER), control
    )
    asyncio.run(_mirrored(control))
    # Each turn stays open, so a case can upload again.
    for each, listed_n in ((worker, 1), (control_worker, 0)):
        each.commit({"listed": listed_n}, done=False)
    source_id = put["source_uri"].rsplit("#", 1)[1]
    probe = Probe(
        base=base,
        mint=mint,
        ch_client=ch_client,
        org=org,
        control=control,
        word=word,
        title=f"Page {document_id}",
        address=assigned_uri(source_id, document_id),
        copy_uri=put["source_uri"],
        worker=worker,
        foreign=unique_org("leak-other"),
    )
    if not listed:
        # The reader's own search, whose receipts the others look up by its request id.
        found = probe.read(READER, "knowledge.search", {"query": f"{word} beacon"})
        assert found.status_code == 200 and word in found.text, found.text[:300]
        probe.request_id = found.headers["X-Request-Id"]
    return probe


async def _mirrored(org: str) -> None:
    """The namespace's mirror made in `org`, as its first stored copy makes it: a read
    names a source with a mirror in its coverage whatever the mirror holds."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app.mirrors import ensure_mirror

    async def current() -> None:
        return None

    ch = get_client()
    try:
        await ch.connect()
        assert await ensure_mirror(org, HOME, still_current=current)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


def probe_reads(probe: Probe) -> list[tuple[str, dict[str, Any]]]:
    """Every read that could show the copy, with the body each sends."""
    query = f"{probe.word} beacon reef harbour"
    return [
        ("search.query", {"query": query}),
        ("knowledge.search", {"query": query, "coverage": "full"}),
        ("knowledge.grep", {"pattern": probe.word}),
        ("knowledge.list", {}),
        ("knowledge.get", {"source_uri": probe.address}),
        ("knowledge.get", {"source_uri": probe.copy_uri}),
        ("memory.ask", {"query": query}),
        ("assistant.ask", {"question": query}),
        ("knowledge.catalog", {}),
        ("knowledge.cards", {}),
        ("knowledge.progress", {}),
        ("knowledge.source.list", {}),
        ("knowledge.source.inspect", {"name": probe.source}),
        ("knowledge.vector_search_status", {}),
        ("knowledge.inspect", {}),
        ("knowledge.reports.list", {}),
        ("run.reliance", {"request_id": probe.request_id or uuid.uuid4().hex}),
    ]


def registered(op: str) -> bool:
    from server.operations.registry import OPERATIONS_BY_NAME

    return op in OPERATIONS_BY_NAME


def counts(value: Any, path: str = "") -> Iterator[tuple[str, int]]:
    """The integer leaves of an answer by path, but for times and versions, which differ
    between two orgs whatever they hold."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from counts(inner, f"{path}.{key}")
    elif isinstance(value, list):
        yield f"{path}[]", len(value)
        for n, inner in enumerate(value):
            yield from counts(inner, f"{path}[{n}]")
    elif isinstance(value, int) and not isinstance(value, bool):
        leaf = path.rsplit(".", 1)[-1]
        if leaf != "ms" and not leaf.endswith(_UNCOUNTED):
            yield path, value


_UNCOUNTED = ("_ms", "_s", "_at", "_seconds", "version", "seq", "epoch")
# The memory search's notes of a step its time bound cut: the spelling lookup ran past its
# timeout (`server.memory.app.search.query_spelling`); the read-your-writes check, its read
# of the namespace's write key or its re-read, ran past its own; or the first pass spent
# the wall budget, so a wanted re-read was skipped (`server.memory.app.search.consistency`).
# None of them reads the copy, so either org's search may carry one on a loaded machine.
_TIMED_OUT = frozenset(
    {
        "memory.search: query_spellings_skipped (TimeoutError)",
        "memory.search: read_your_writes_unchecked (TimeoutError)",
        "memory.search: read_your_writes_unchecked (the wall budget was spent)",
    }
)


def _without_time_bound_notes(value: Any) -> Any:
    """An answer without the notes of `_TIMED_OUT` in any `degraded` list, and without
    every `degraded` list left empty: an answer that nothing degraded carries no
    `degraded` key."""
    if isinstance(value, list):
        return [_without_time_bound_notes(inner) for inner in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, inner in value.items():
        if key == "degraded" and isinstance(inner, list):
            inner = [n for n in inner if not (isinstance(n, str) and n in _TIMED_OUT)]
            if not inner:
                continue
        out[key] = _without_time_bound_notes(inner)
    return out


def _unsent(answer: httpx.Response, sent: Iterable[Any]) -> str:
    """The answer's text with each value that repeats one the call sent, whole, blanked: an
    echo of the request discloses nothing, while a longer value that holds a sent one, such
    as an address with more after it, is kept whole."""
    echoes = {value for value in sent if isinstance(value, str)}

    def blank(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: blank(inner) for key, inner in value.items()}
        if isinstance(value, list):
            return [blank(inner) for inner in value]
        return "" if isinstance(value, str) and value in echoes else value

    try:
        return json.dumps(blank(answer.json()))
    except ValueError:
        return answer.text


_MODEL_INPUT = ".completion.usage.input"
# The assistant's model input holds each read's `degraded` notes, `_TIMED_OUT` ones included
# (docs/architecture/assistant.md#read-times), and its answer lists none of them. The
# re-ask assumes a difference the copy makes recurs on every ask, where a time bound's need
# not: an ask whose model inputs alone differ is asked up to this many times in all.
_ASKS = 3

# The counts of one read in the probe's org and in the control org.
_Pair = tuple[dict[str, int], dict[str, int]]


def _settled(ask: Callable[[], _Pair | None], asks: int) -> _Pair | None:
    """The last pair `ask` answered in up to `asks` calls, each made while the pair before
    differed in `_MODEL_INPUT` alone, or None when the first call answered None. A later
    call that answers None keeps the pair before it, so a refusal never clears a
    difference; only an equal pair settles it."""
    pair = ask()
    for _ in range(1, asks):
        if pair is None or set(_differ(*pair)) != {_MODEL_INPUT}:
            break
        pair = ask() or pair
    return pair


def _paired(
    probe: Probe, principal: Principal, op: str, body: dict[str, Any], hidden: tuple[str, ...]
) -> _Pair | None:
    """The counts (`_without_time_bound_notes`) of one read of `op` as `principal` in the
    probe's org and in the control org, or None when both refuse with one status. Fails
    when the first names any of `hidden` outside an echo, or the two answer with
    different statuses."""
    seen = probe.read(principal, op, body)
    leaked = [s for s in hidden if s in _unsent(seen, body.values())]
    assert not leaked, (principal.name, op, leaked, seen.text[:400])
    held = probe.read(principal, op, body, org=probe.control)
    assert seen.status_code == held.status_code, (principal.name, op, seen.text[:300])
    if seen.status_code != 200:
        return None
    seen_counts = dict(counts(_without_time_bound_notes(seen.json())))
    held_counts = dict(counts(_without_time_bound_notes(held.json())))
    return seen_counts, held_counts


def assert_invisible(
    probe: Probe, principals: Iterable[Principal], *, by_address: bool = True
) -> None:
    """Fails when a read of any of `principals` names the probe's word, title, either of
    its addresses or the mark only a mirror copy's address ends with (`#<source id>`) in
    any value but an echo of one the call sent, or answers or counts other than the same
    read of the control org, the assistant's model input among them: the offline provider
    counts the bytes of its prompt, which hold no read's time. A note of `_TIMED_OUT` is
    counted in neither answer, and an ask whose model inputs alone differ is asked again
    (`_ASKS`, `_settled`). The source id alone is no leak: the source list shows every
    reader its address prefix. Without `by_address` the reads of the copy's own address
    are left out: a copy shared org-wide or by link is served there to every reader its
    list admits, and hidden only from search and listing."""
    from server.knowledge.domain.sources import mirror_uri_suffix

    mark = mirror_uri_suffix(probe.copy_uri.rsplit("#", 1)[1])
    hidden = (probe.word, probe.title, probe.address, probe.copy_uri, mark)
    for principal in principals:
        for op, body in probe_reads(probe):
            if not registered(op) or (not by_address and op == "knowledge.get"):
                continue
            asks = _ASKS if op == "assistant.ask" else 1
            pair = _settled(partial(_paired, probe, principal, op, body, hidden), asks)
            if pair is not None:
                assert pair[0] == pair[1], (principal.name, op, _differ(*pair))


def assert_unnamed(probe: Probe, principals: Iterable[Principal]) -> None:
    """Fails when a read of any of `principals` names the probe's word, title or either of
    its addresses in any value but an echo of one the call sent. Unlike `assert_invisible`
    it compares no count and allows the mirror's mark: a principal a list names may read
    another copy of the same source, and a source's own state may change its answers."""
    hidden = (probe.word, probe.title, probe.address, probe.copy_uri)
    for principal in principals:
        for op, body in probe_reads(probe):
            if not registered(op):
                continue
            seen = probe.read(principal, op, body)
            leaked = [s for s in hidden if s in _unsent(seen, body.values())]
            assert not leaked, (principal.name, op, leaked, seen.text[:400])


def _differ(seen: dict[str, int], held: dict[str, int]) -> dict[str, tuple[Any, Any]]:
    return {
        key: (seen.get(key), held.get(key))
        for key in sorted(set(seen) | set(held))
        if seen.get(key) != held.get(key)
    }


__all__ = [
    "READER",
    "FakeWorker",
    "Principal",
    "Probe",
    "access",
    "assert_invisible",
    "assert_unnamed",
    "bot_exchange_token",
    "fake_worker",
    "leak_probe",
    "probe_reads",
    "session",
    "sso_account",
    "sso_group",
    "sso_user",
]
