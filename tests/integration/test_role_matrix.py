"""The role matrix: every role Loom gives, alone and held together, against every kind of
namespace an org holds, over real HTTP against a server that requires auth. The rules it
checks are in docs/architecture/security.md, "Operators and tenant content".

The world, seeded through ops: the operators' org O, with a standard namespace S_O and
member P's own namespace; org A, with a standard namespace S, a restricted namespace R,
member M's own namespace and personal collection, a shared collection C and a repository;
and org B. `_PRINCIPALS` names who acts there. Each principal reads, writes, lists, searches
and grants on each target of A, and `EXPECTED` is the table of what its rule gives. The
other cases send the principals of other orgs into A, and read a removed person and a
deleted org.

The file runs in every tenant-isolation check, Loom Lite's included, so it uses only what
a ClickHouse-only deployment serves.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from server.auth.authz import ORG_ADMIN_OTHER_TOKENS_REACH
from tests.integration import _in_process
from tests.integration._eventually import acl_change_adopted, registry_change_adopted, wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org

# A principal: its number in `_PRINCIPALS`, or the name of one who keeps a target of A.
Who = int | str

KEY = "rm/fact/canary"
# What a refusal, a missing row or an empty answer may be; never a 5xx.
_HIDDEN = (200, 403, 404)
_PRINCIPALS: dict[Who, str] = {
    1: "platform admin, member of O, no platform grant",
    2: "the same, with a live writer platform grant on S",
    3: "the same, after that grant expired",
    4: "the same, from a third-party session",
    5: "platform-admin operations token",
    6: "A's org admin, own token",
    7: "a token A's org admin delegated",
    8: "A's org admin's own sign-in, granted writer on R",
    9: "S's admin",
    10: "S's writer",
    11: "S's viewer",
    12: "member M",
    13: "an agent scoped to S at viewer",
    14: "a token S's writer delegated at viewer",
    15: "B's org admin",
    16: "a writer token of org *",
    17: "a member granted writer on R after signing in",
    18: "a member who joined S by a writer invitation",
    19: "the installer: platform admin and org admin of O",
    20: "an org admin of O with no platform role",
    "keeper": "R's admin",
    "curator": "C's curator",
    "maintainer": "the repository's maintainer",
    "p": "member P of O",
}


def _named(who: Who) -> str:
    """A principal as a failure message names it: its key and what it is."""
    return f"{who} ({_PRINCIPALS[who]})"


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """The matrix runs against a server that requires a bearer, as the tenant-isolation
    checks do: one that admits a call without a token has no roles to check."""
    r = httpx.get(f"{control_plane_url}/v1/me/service_accounts", timeout=10.0)
    assert r.status_code == 401, (
        f"a call without a bearer got {r.status_code}: run this file against a server "
        "with LOOM_AUTH_REQUIRED=true"
    )


def _mint(subject: str, org: str, namespaces: list[str], roles: list[str], **claims: Any) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject, org=org, namespaces=namespaces, roles=roles, ttl_seconds=3600, **claims
    )


def _person(subject: str, org: str, roles: list[str], *, own: str = "", **claims: Any) -> str:
    """A person's token, whose claim names their own namespace: what else they reach,
    their grants and their roles decide."""
    namespaces = [own or f"personal-{subject}"]
    return _mint(subject, org, namespaces, roles, is_service_account=False, **claims)


def _sign_in(subject: str, org: str, roles: list[str], *, first_party: bool = True) -> str:
    """A sign-in session's token of the person's roles: Loom's own (`first_party`, the
    dashboard or `loom login`), or a third-party client's, which wields no operations role
    and holds no org admin's reach."""
    session = f"s-{uuid.uuid4().hex[:8]}"
    return _person(subject, org, roles, session_id=session, first_party=first_party)


def _call(
    http: httpx.Client, token: str, op: str, body: dict[str, Any], *, timeout: float = 60.0
) -> httpx.Response:
    """`op` at its route, past any rate limit: the matrix sends many calls per token."""
    headers = {"Authorization": f"Bearer {token}"}
    return past_rate_limit_sync(
        lambda: http.post(f"/v1/{op}", json=body, headers=headers, timeout=timeout)
    )


def _ok(http: httpx.Client, token: str, op: str, body: dict[str, Any], **kw: Any) -> dict[str, Any]:
    r = _call(http, token, op, body, **kw)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    answer: dict[str, Any] = r.json()
    return answer


def _message(r: httpx.Response) -> str:
    detail = r.json().get("detail")
    return str(detail.get("message", "")) if isinstance(detail, dict) else str(detail)


def _no_directory(r: httpx.Response) -> bool:
    """Whether `r` is the answer of an org op where the deployment keeps no org directory."""
    detail = r.json().get("detail") if r.status_code == 503 else None
    return isinstance(detail, dict) and detail.get("code") == "ORG_REGISTRY_UNAVAILABLE"


@dataclasses.dataclass
class World:
    http: httpx.Client  # the server under test
    tag: str
    # Whether the deployment keeps an org directory, so `org.create` made A and B.
    kept: bool
    o: str
    a: str
    handle: str  # M's handle, and the platform admin's subject
    s_o: str
    p_ns: str
    s: str
    r: str
    m_ns: str
    c: str
    repo: str
    # principal -> token: 1-20 as `_PRINCIPALS` numbers them, P (a member of O), and the
    # keepers of A's targets by name: R's admin, C's curator, the repository's maintainer.
    tokens: dict[Who, str]
    subjects: dict[Who, str]
    # namespace -> the canary text written there
    canary: dict[str, str]
    # namespace -> the id and the version of the canary's memory row
    ids: dict[str, str]
    versions: dict[str, int]
    # A's org pattern, an erasure of A, and a document in S
    pattern_id: str
    erasure_id: str
    document: str

    def leaked(self, text: str, *, but: frozenset[str] = frozenset()) -> list[str]:
        """The namespaces, but those in `but`, whose canary `text` carries."""
        return [ns for ns, value in self.canary.items() if ns not in but and _shows(value, text)]


@pytest.fixture(scope="module")
def world(control_plane_url: str) -> Iterator[World]:
    """The seeded world, built once: no case changes what another reads (they run in any
    order), so a removal and a deletion each make their own person and org."""
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as http:
        yield _build(http)


def _create_org(http: httpx.Client, operations: str, org: str) -> bool:
    """Make `org` with `org.create`, and answer whether the deployment keeps an org
    directory: with no router under the Postgres authority it keeps none, and the op
    answers 503 `ORG_REGISTRY_UNAVAILABLE` and makes nothing; under the ClickHouse
    authority it always makes the org."""
    r = _call(http, operations, "org.create", {"name": org})
    if _no_directory(r):
        health = http.get("/v1/health", timeout=30.0).json()
        assert health.get("storage_authority") == "postgres", r.text[:300]
        return False
    assert r.status_code == 200, r.text[:300]
    return True


def _canary(where: str) -> str:
    return f"zqrolematrix{uuid.uuid4().hex[:10]} the {where} runbook keeps the night shift"


def _shows(canary: str, text: str) -> bool:
    """Whether `text` carries `canary`, by its unique first word: an answer that cuts,
    highlights or rewrites the sentence still shows it."""
    return canary.split()[0] in text


def _write(
    http: httpx.Client, token: str, org: str, ns: str, value: str, key: str = KEY, **fields: Any
) -> dict[str, Any]:
    """memory.set's answer, which names the row's `memory_id` and `version`."""
    body = {"org": org, "namespace": ns, "agent": "a", "memory_key": key, "value": value}
    body |= fields
    return _ok(http, token, "memory.set", body)


def _tokens(
    sub: dict[Who, str], *, ops_org: str, org_a: str, org_b: str, standard: str, restricted: str
) -> dict[Who, str]:
    """Every principal's token but the delegated ones (7 and 14), which their parents mint
    once the world holds what they delegate. Each is minted with the test signing key and
    the claims its real path gives it: an org admin's token carries org_admin, and a sign-in
    is a session token of the person's roles, so no principal needs an org admin row or a
    directory."""
    member = ["writer", "platform_admin"]
    # The platform admin as a member of O: Loom's own sign-in wields platform_admin beside
    # the member role (1, 2 and 3 are one token, read before, during and after the grant).
    one = _sign_in(sub[1], ops_org, member)
    tokens: dict[Who, str] = {1: one, 2: one, 3: one}
    tokens[4] = _sign_in(sub[4], ops_org, member, first_party=False)
    tokens[5] = _mint(sub[5], "*", ["*"], ["platform_admin"])
    tokens[6] = _person(sub[6], org_a, ["org_admin"], own="*")
    tokens[8] = _sign_in(sub[8], org_a, ["org_admin"])
    for n in (9, 10, 11, 12, 17, 18, "curator", "maintainer"):
        tokens[n] = _sign_in(sub[n], org_a, ["writer"])
    tokens[13] = _mint(sub[13], org_a, [standard], [], ns_roles={standard: "viewer"})
    tokens[15] = _person(sub[15], org_b, ["org_admin"], own="*")
    tokens[16] = _mint(sub[16], "*", ["*"], ["writer"])
    tokens[19] = _sign_in(sub[19], ops_org, ["org_admin", "platform_admin"])
    tokens[20] = _sign_in(sub[20], ops_org, ["org_admin"])
    tokens["p"] = _sign_in(sub["p"], ops_org, ["writer"])
    tokens["keeper"] = _person(sub["keeper"], org_a, ["admin"], own=restricted)
    return tokens


def _build(http: httpx.Client) -> World:
    tag = uuid.uuid4().hex[:6]
    o, a, b = unique_org("rm-ops"), unique_org("rm-a"), unique_org("rm-b")
    # M's handle is the platform admin's subject too: a read under the bare name in A would
    # admit the platform admin to M's namespaces.
    handle = f"mara-{tag}"
    sub: dict[Who, str] = {n: handle for n in (1, 2, 3, 4, 12)}
    sub |= {5: f"sa:rm-ops-{tag}", 6: f"ann-{tag}", 8: f"ann-{tag}", 9: f"sid-{tag}"}
    sub |= {10: f"wes-{tag}", 11: f"val-{tag}", 13: f"sa:rm-agent-{tag}", 15: f"ben-{tag}"}
    sub |= {16: f"fleet-{tag}", 17: f"kit-{tag}", 18: f"ivy-{tag}", 19: f"root-{tag}"}
    sub |= {20: f"olga-{tag}", "p": f"pat-{tag}", "keeper": f"kee-{tag}"}
    sub |= {"curator": f"cur-{tag}", "maintainer": f"mai-{tag}"}
    s, r, c, repo = f"rm-s-{tag}", f"rm-r-{tag}", f"col-rm-{tag}", f"rm-code-{tag}"
    s_o, p_ns, m_ns = f"rm-so-{tag}", f"personal-{sub['p']}", f"personal-{handle}"
    tokens = _tokens(sub, ops_org=o, org_a=a, org_b=b, standard=s, restricted=r)
    kept = _create_org(http, tokens[5], a)
    if kept:
        assert _create_org(http, tokens[5], b)

    # O: its org admin registers S_O; P's first call provisions P's own namespace.
    registered = {"org": o, "namespace": s_o, "owner_email": sub[20]}
    _ok(http, tokens[20], "namespace.register", registered)
    canary = {ns: _canary(ns) for ns in (s_o, p_ns, s, r, m_ns, c)}
    rows = {s_o: _write(http, tokens[20], o, s_o, canary[s_o])}
    rows[p_ns] = _write(http, tokens["p"], o, p_ns, canary[p_ns])

    # A: S by its admin, who grants its writer and viewer; R by its keeper, restricted; C by
    # its curator; the repository by its maintainer; M's own namespace at M's first call.
    _ok(http, tokens[9], "namespace.register", {"org": a, "namespace": s, "owner_email": sub[9]})
    for n, role in ((10, "writer"), (11, "viewer")):
        grant = {"org": a, "namespace": s, "subject": sub[n], "role": role}
        _ok(http, tokens[9], "grants.create", grant)
    registered = {"org": a, "namespace": r, "owner_email": sub["keeper"]}
    _ok(http, tokens["keeper"], "namespace.register", registered)
    registered["classification"] = "restricted"
    _ok(http, tokens["keeper"], "namespace.register", registered)
    _ok(http, tokens["curator"], "collection.create", {"org": a, "namespace": c})
    _repository(http, tokens["maintainer"], a, repo, sub["maintainer"])
    changed = time.monotonic()
    for ns, who in ((s, 9), (r, "keeper"), (m_ns, 12), (c, "curator")):
        rows[ns] = _write(http, tokens[who], a, ns, canary[ns])

    # A's org admin grants its own sign-in writer on R, and R's keeper grants kit, who had
    # signed in already, writer there.
    on_r = {"org": a, "namespace": r, "role": "writer"}
    _ok(http, tokens[6], "grants.create", {**on_r, "subject": sub[8]})
    _ok(http, tokens["keeper"], "grants.create", {**on_r, "subject": sub[17]})
    # S's admin invites an email no account holds; ivy, signed in, opens the link.
    invite = {"org": a, "namespace": s, "to": f"ivy-{tag}@example.com", "role": "writer"}
    invited = _ok(http, tokens[9], "grants.invite", invite)
    assert invited["outcome"] == "invited", invited
    (secret,) = parse_qs(urlsplit(invited["link_path"]).fragment)["invite"]
    accept = {"org": a, "namespace": s, "secret": secret}
    assert _ok(http, tokens[18], "grants.accept_invite", accept)["role"] == "writer"
    # The tokens A's org admin and S's writer delegate, through the route a person mints
    # their tools' tokens by.
    tokens[7] = _delegated(http, tokens[6], {})
    tokens[14] = _delegated(http, tokens[10], {"namespaces": [s], "role": "viewer"})

    pattern = {"org": a, "namespace": s, "pattern": f"rm-forbidden-{tag}", "scope": "org"}
    pattern_id = str(_ok(http, tokens[6], "blacklist.add", pattern)["pattern_id"])
    erasure = {"org": a, "scope_type": "user_id", "scope_value": f"rm-nobody-{tag}"}
    erasure_id = _erasure(http, tokens[6], {**erasure, "requester": sub[6]})
    document = f"docs/runbook-{tag}.txt"
    added = {"org": a, "namespace": s, "source_uri": document, "content": canary[s]}
    added["original_bytes_b64"] = base64.b64encode(canary[s].encode()).decode()
    _ok(http, tokens[9], "knowledge.add", {**added, "original_filename": "runbook.txt"})
    _hold_and_decide(http, tokens[9], a, s, document)
    acl_change_adopted()
    registry_change_adopted(changed)
    w = World(
        http=http,
        tag=tag,
        kept=kept,
        o=o,
        a=a,
        handle=handle,
        s_o=s_o,
        p_ns=p_ns,
        s=s,
        r=r,
        m_ns=m_ns,
        c=c,
        repo=repo,
        tokens=tokens,
        subjects=sub,
        canary=canary,
        ids={ns: str(row["memory_id"]) for ns, row in rows.items()},
        versions={ns: int(row["version"]) for ns, row in rows.items()},
        pattern_id=pattern_id,
        erasure_id=erasure_id,
        document=document,
    )
    _searchable(w)
    return w


def _hold_and_decide(http: httpx.Client, admin: str, org: str, ns: str, document: str) -> None:
    """A legal hold on `document` and an entity decision in `ns`, which `ns`'s admin then
    lists: the probes of `knowledge.legal_hold.list` and `entity.history` across orgs
    compare an answer that holds a row with the answer for a made-up name."""
    where = {"org": org, "namespace": ns}
    targets = [{"kind": "document", "value": document}]
    hold = {**where, "reason": "the role matrix holds the runbook", "targets": targets}
    assert _ok(http, admin, "knowledge.legal_hold.place", hold)["placed"] is True
    decision = {**where, "decision": "not_entity", "entity": "rm-entity", "allow_unknown": True}
    decision |= {"reason": "a placeholder", "dry_run": False}
    assert _ok(http, admin, "entity.decide", decision)["applied"] is True
    assert _ok(http, admin, "knowledge.legal_hold.list", where)["holds"]
    assert _ok(http, admin, "entity.history", where)["decisions"]


def _repository(http: httpx.Client, token: str, org: str, namespace: str, maintainer: str) -> None:
    """A repository its maintainer registered: the code namespace through
    `namespace.register`, and its registry entry through the store call `code.repo.add`
    makes, as a server without the repository-job sandbox adds none from a request."""
    from server.code.app.index import repo_registry

    body = {"org": org, "namespace": namespace, "owner_email": maintainer, "kind": "code"}
    _ok(http, token, "namespace.register", body)
    _in_process.run(
        lambda: repo_registry.insert_entry(
            org=org,
            namespace=namespace,
            repo=f"it/{namespace}",
            branch="main",
            classification="standard",
            join_policy="closed",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by=maintainer,
        )
    )


def _delegated(http: httpx.Client, parent: str, body: dict[str, Any]) -> str:
    made = http.post(
        "/v1/me/service_accounts.create",
        json={"name": f"rm-{uuid.uuid4().hex[:8]}", **body},
        headers={"Authorization": f"Bearer {parent}"},
    )
    assert made.status_code == 200, made.text[:400]
    return str(made.json()["token"])


def _erasure(http: httpx.Client, token: str, body: dict[str, Any]) -> str:
    """The id of an erasure `token` asks for, through its preview when the op asks one."""
    answer = _ok(http, token, "erasure.request", body)
    if not answer.get("erasure_id") and answer.get("preview_sha256"):
        answer = _ok(
            http, token, "erasure.request", {**body, "preview_sha256": answer["preview_sha256"]}
        )
    return str(answer["erasure_id"])


def _search(w: World, token: str, org: str, ns: str, text: str, **extra: Any) -> httpx.Response:
    body = {"org": org, "namespace": ns, "query": text, "namespace_scope": "all_mine"}
    return _call(w.http, token, "search.query", {**body, "top_k": 20, **extra})


def _searchable(w: World) -> None:
    """The positive control: each memory canary's writer finds it, so a search that finds
    no canary later cannot pass by accident."""
    writers = {w.s_o: 20, w.p_ns: "p", w.s: 9, w.r: "keeper", w.m_ns: 12}
    for ns, who in writers.items():
        org = w.o if ns in (w.s_o, w.p_ns) else w.a
        wait_until(
            lambda ns=ns, who=who, org=org: _shows(
                w.canary[ns], _search(w, w.tokens[who], org, ns, w.canary[ns]).text
            ),
            max_wait=60,
            description=f"the canary of {ns} to be found by its writer",
        )


# Who reads, writes, grants and lists on each target of A. `keeper`, `curator` and
# `maintainer` keep R, C and the repository. The org admin's own token (6) and own sign-in
# (8) read and write S and M's namespace by its reach; only a grant opens R, and the sign-in
# holds one there; the token it delegated (7) holds no reach. 13 and 14 hold viewer on S.
EXPECTED: dict[str, dict[str, set[Who]]] = {
    "read": {
        "S": {2, 6, 8, 9, 10, 11, 13, 14, 18},
        "R": {8, 17, "keeper"},
        "M": {6, 8, 12},
        "C": {"curator"},
    },
    "write": {
        "S": {2, 6, 8, 9, 10, 18},
        "R": {8, 17, "keeper"},
        "M": {6, 8, 12},
        "C": {"curator"},
    },
    "grant": {
        "S": {6, 8, 9},
        "R": {6, 8, "keeper"},
        "M": {6, 8, 12},
        "C": {6, 8, "curator"},
        "repository": {6, 8, "maintainer"},
    },
    # A listing names what a claim or grant opens, never what org reach does.
    "list": {
        "S": {2, 9, 10, 11, 13, 14, 18},
        "R": {8, 17, "keeper"},
        "M": {12},
        "C": {"curator"},
        "repository": {"maintainer"},
    },
}


def _targets(w: World) -> dict[str, str]:
    return {"S": w.s, "R": w.r, "M": w.m_ns, "C": w.c, "repository": w.repo}


def _answered(r: httpx.Response, what: str) -> bool:
    """Whether a call was admitted (200), else refused or answered as missing."""
    assert r.status_code in _HIDDEN, f"{what}: {r.status_code} {r.text[:300]}"
    return r.status_code == 200


def _gives(r: httpx.Response, value: str, what: str) -> bool:
    """Whether a read's answer gives the row that holds the canary `value`."""
    return (_answered(r, what) and bool(r.json().get("found"))) or _shows(value, r.text)


def _observe(w: World, who: Who) -> tuple[dict[str, set[str]], list[str]]:
    """What principal `who` does on each target of A: op -> the targets it was admitted
    to, and every canary of a namespace it does not read that an answer carried."""
    token = w.tokens[who]
    done: dict[str, set[str]] = {op: set() for op in (*EXPECTED, "search")}
    principal = _named(who)
    leaks: list[str] = []
    readable: set[str] = set()
    for name, ns in _targets(w).items():
        if name != "repository":
            key = {"org": w.a, "namespace": ns, "agent": "a", "memory_key": KEY}
            r = _call(w.http, token, "memory.get", key)
            if _answered(r, f"{principal} read {name}") and r.json().get("found"):
                assert r.json()["value"] == w.canary[ns], r.text[:300]
                done["read"].add(name)
                readable.add(ns)
            written = {**key, "memory_key": f"rm/probe/{who}", "value": f"probe by {who}"}
            if _answered(_call(w.http, token, "memory.set", written), f"{principal} write {name}"):
                done["write"].add(name)
        probe = {"org": w.a, "namespace": ns, "subject": f"rm-probe-{w.tag}", "role": "viewer"}
        if _answered(_call(w.http, token, "grants.create", probe), f"{principal} grant {name}"):
            done["grant"].add(name)
    for name, ns in _targets(w).items():
        if name in ("repository", "C"):
            continue
        r = _search(w, token, w.a, ns, w.canary[ns])
        if _answered(r, f"{principal} search {name}") and _shows(w.canary[ns], r.text):
            done["search"].add(name)
        leaks += [f"search {name}: {ns}" for ns in w.leaked(r.text, but=frozenset(readable))]
    r = _call(w.http, token, "namespace.list_accessible", {"org": w.a})
    if _answered(r, f"{principal} list"):
        listed = {row["namespace"] for row in r.json().get("rows", [])}
        done["list"] = {name for name, ns in _targets(w).items() if ns in listed}
    return done, leaks


def _expected(who: Who) -> dict[str, set[str]]:
    return {
        op: {t for t, admitted in table.items() if who in admitted}
        for op, table in EXPECTED.items()
    }


def _mismatches(w: World, principals: list[Who]) -> list[str]:
    found = []
    for who in principals:
        done, leaks = _observe(w, who)
        want, name = _expected(who), _named(who)
        for op in EXPECTED:
            if done[op] != want[op]:
                found.append(f"{name} {op}: got {sorted(done[op])}, rule gives {sorted(want[op])}")
        # A search finds what its principal reads. C is checked by its reads and writes
        # alone: the positive control proves a search only where it ran.
        if done["search"] != want["read"] - {"C"}:
            found.append(
                f"{name} search: got {sorted(done['search'])}, reads {sorted(want['read'])}"
            )
        found += [f"{name} leaked by {leak}" for leak in leaks]
    return found


_VOLATILE = {"request_id", "took_ms", "elapsed_ms", "latency_ms", "served_at", "as_of"}


def _normal(text: str) -> Any:
    """An answer without what differs between two calls of one op: request ids and times."""
    try:
        body = json.loads(text)
    except ValueError:
        return text

    def strip(v: Any) -> Any:
        if isinstance(v, dict):
            return {
                k: strip(x) for k, x in v.items() if k not in _VOLATILE and not k.endswith("_at")
            }
        if isinstance(v, list):
            return [strip(x) for x in v]
        return v

    return strip(body)


def _alike(real: httpx.Response, made_up: httpx.Response, value: str, other: str) -> str:
    """'' when the answer for the real `value` reads as the one for the made-up `other`."""
    if real.status_code != made_up.status_code or real.status_code not in _HIDDEN:
        return f"{real.status_code} {real.text[:200]} / {made_up.status_code} {made_up.text[:200]}"
    if _normal(real.text.replace(value, other)) != _normal(made_up.text):
        return f"{real.text[:300]} / {made_up.text[:300]}"
    return ""


@dataclasses.dataclass(frozen=True)
class Probe:
    """One path across orgs: `op` with the body `body(value)`, sent for the real value
    and for a made-up one."""

    name: str
    op: str
    body: Callable[[str], dict[str, Any]]
    real: str
    made_up: str


def _probes(w: World, ns: str) -> list[Probe]:
    """The paths across orgs into A, aimed at namespace `ns` and the canary's memory row
    there, each against a made-up name, id or org."""
    a, nowhere, made_up_id = w.a, f"rm-none-{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
    memory_id = w.ids[ns]
    other_org = f"it-rm-none-{uuid.uuid4().hex[:8]}"
    key = {"agent": "a", "memory_key": KEY}
    day = datetime.now(UTC).date()
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    until = datetime.now(UTC).isoformat()

    def by_id(op: str, **extra: Any) -> Probe:
        return Probe(op, op, lambda v: {"org": a, "memory_id": v, **extra}, memory_id, made_up_id)

    def in_ns(name: str, op: str, **extra: Any) -> Probe:
        return Probe(name, op, lambda v: {"org": a, "namespace": v, **extra}, ns, nowhere)

    def in_org(op: str, **extra: Any) -> Probe:
        return Probe(op, op, lambda v: {"org": v, **extra}, a, other_org)

    return [
        by_id("memory.get_by_id"),
        # The row's version before update_by_id writes a new head: an admitted caller is
        # refused the live head, and told nothing was redacted for a made-up id.
        by_id("memory.redact", version=w.versions[ns]),
        by_id("memory.update_by_id", value="changed"),
        by_id("memory.verify"),
        Probe(
            "decision.review",
            "decision.review",
            lambda v: {"org": a, "namespace": ns, "memory_id": v, "action": "confirm"},
            memory_id,
            made_up_id,
        ),
        Probe(
            "erasure.status",
            "erasure.status",
            lambda v: {"erasure_id": v},
            w.erasure_id,
            made_up_id,
        ),
        Probe(
            "blacklist.remove",
            "blacklist.remove",
            lambda v: {"org": a, "pattern_id": v},
            w.pattern_id,
            made_up_id,
        ),
        in_ns("search fan-out", "search.query", query=w.canary[w.s], namespace_scope="all_mine"),
        Probe(
            "search naming namespaces",
            "search.query",
            lambda v: {
                "org": a,
                "namespace": v,
                "query": w.canary[w.s],
                "namespaces": [v, w.r, w.c, w.m_ns],
            },
            ns,
            nowhere,
        ),
        in_org("namespace.list_accessible"),
        in_ns("memory.get", "memory.get", **key),
        Probe(
            "memory.get on C",
            "memory.get",
            lambda v: {"org": a, "namespace": v, **key},
            w.c,
            f"col-rm-none-{uuid.uuid4().hex[:6]}",
        ),
        in_ns("entity.history", "entity.history"),
        in_ns("memory.related", "memory.related", **key),
        Probe(
            "code.search",
            "code.search",
            lambda v: {"org": a, "namespace": v, "query": "main"},
            w.repo,
            nowhere,
        ),
        in_org("code.repos"),
        in_org("audit.list"),
        in_org("audit.reads"),
        in_org("cost.summary", from_date=day.isoformat(), to_date=day.isoformat()),
        in_org("cost.budget_status"),
        in_org("compliance.export", since=since, until=until),
        Probe(
            "erasure.export",
            "erasure.export",
            lambda v: {"org": a, "scope_type": "namespace", "scope_value": v, "requester": "rm"},
            ns,
            nowhere,
        ),
        in_org("erasure.list"),
        in_ns("knowledge.legal_hold.list", "knowledge.legal_hold.list"),
    ]


def _document_paths(w: World, token: str, ns: str) -> list[str]:
    """knowledge.download of S's document and knowledge.upload into S, each against a made-up
    namespace: what differs between the two answers, and any canary they carry."""
    data = b"an upload from another org"
    headers = {"Authorization": f"Bearer {token}"}
    found = []

    def download(v: str) -> httpx.Response:
        params = {"org": w.a, "namespace": v, "source_uri": w.document}
        return past_rate_limit_sync(
            lambda: w.http.get("/v1/knowledge.download", params=params, headers=headers)
        )

    def upload(v: str) -> httpx.Response:
        params = {"org": w.a, "namespace": v, "filename": "x.md"}
        params["sha256"] = hashlib.sha256(data).hexdigest()
        return past_rate_limit_sync(
            lambda: w.http.post(
                "/v1/knowledge.upload", content=data, params=params, headers=headers
            )
        )

    nowhere = f"rm-none-{uuid.uuid4().hex[:8]}"
    for path, send in (("knowledge.download", download), ("knowledge.upload", upload)):
        real, made_up = send(ns), send(nowhere)
        if differs := _alike(real, made_up, ns, nowhere):
            found.append(f"{path}: {differs}")
        found += [f"{path} leaked {n}" for n in w.leaked(real.text)]
    return found


def _org_writes(w: World, who: Who, ns: str) -> list[str]:
    """The org-level writes into A, each answered with the org refusal: registering `ns`
    again, joining it and creating C again, alike for an existing name and a made-up one,
    and revoking a delegation."""
    token, name = w.tokens[who], _named(who)
    nowhere = f"rm-none-{uuid.uuid4().hex[:8]}"
    found = []
    for op, extra, real_name, made_up in (
        ("namespace.register", {"owner_email": "rm"}, ns, nowhere),
        ("namespace.join", {"role": "viewer"}, ns, nowhere),
        ("collection.create", {}, w.c, f"col-{nowhere}"),
    ):
        real = _call(w.http, token, op, {"org": w.a, "namespace": real_name, **extra})
        other = _call(w.http, token, op, {"org": w.a, "namespace": made_up, **extra})
        if real.status_code != 403:
            found.append(f"{name} {op}: {real.status_code} {real.text[:200]}")
        elif differs := _alike(real, other, real_name, made_up):
            found.append(f"{name} {op}: {differs}")
    # The org refusal comes before the consent is looked up, which answers A's own members
    # 404 for a made-up id.
    revoke = {"org": w.a, "consent_id": uuid.uuid4().hex}
    r = _call(w.http, token, "delegation.revoke", revoke)
    if r.status_code != 403:
        found.append(f"{name} delegation.revoke: {r.status_code} {r.text[:200]}")
    return found


def _grants_naming(w: World, who: Who) -> list[tuple[str, str, str]]:
    """The grants on A's targets that name `who` by its subject or its operator spelling:
    (namespace, subject, role). M's own grants name the platform admin's subject too."""
    spellings = {w.subjects[who], f"platform:{w.subjects[who]}"}
    rows = []
    for ns in _targets(w).values():
        listed = _ok(w.http, w.tokens[6], "grants.list", {"org": w.a, "namespace": ns})["rows"]
        rows += [(ns, row["subject"], row["role"]) for row in listed if row["subject"] in spellings]
    return sorted(rows)


def _across_orgs(w: World, who: Who, ns: str, *, skip: frozenset[str] = frozenset()) -> list[str]:
    """The paths into A for principal `who`, aimed at namespace `ns` and the canary's row
    there: what answers otherwise than for a made-up name or id, what carries a canary,
    and any grant in A that names `who` afterwards that did not before."""
    before, name = _grants_naming(w, who), _named(who)
    found = []
    for probe in _probes(w, ns):
        if probe.name in skip:
            continue
        real = _call(w.http, w.tokens[who], probe.op, probe.body(probe.real))
        made_up = _call(w.http, w.tokens[who], probe.op, probe.body(probe.made_up))
        if differs := _alike(real, made_up, probe.real, probe.made_up):
            found.append(f"{name} {probe.name}: {differs}")
        found += [f"{name} {probe.name} leaked {n}" for n in w.leaked(real.text)]
    found += [f"{name} {f}" for f in _document_paths(w, w.tokens[who], ns)]
    found += _org_writes(w, who, ns)
    after = _grants_naming(w, who)
    return found + [f"{name} now holds {row}" for row in after if row not in before]


# The principals of the matrix, and with them O's member P. 2 and 3 are 1's token while a
# platform grant is live and after it ended (`test_a_platform_grant_...`).
_MATRIX: list[Who] = [1, 4, 5, *range(6, 21), "keeper", "curator", "maintainer"]
_EVERYONE: list[Who] = [*_MATRIX, "p"]


def _revocations_adopted() -> None:
    """A revoked subject, and an org that is no longer active, reach every server process
    at its next read of the revocation list and the org states, one
    LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS apart."""
    time.sleep(float(os.environ.get("LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS", "30")) + 2.0)


def _platform_grant(w: World, ends: datetime) -> None:
    """A's org admin grants the platform admin writer on S until `ends`."""
    grant = {"org": w.a, "namespace": w.s, "subject": f"platform:{w.handle}", "role": "writer"}
    grant |= {"expires_at": ends.isoformat(), "reason": "support ticket for the night shift"}
    _ok(w.http, w.tokens[6], "grants.create", grant)
    acl_change_adopted()


def _actor(w: World, reader: Who, org: str, ns: str, key: str) -> str:
    body = {"org": org, "namespace": ns, "agent": "a", "memory_key": key}
    return str(_ok(w.http, w.tokens[reader], "memory.get", body)["actor"])


def _platform_uses(w: World) -> list[dict[str, Any]]:
    """The audit rows of S that record a namespace a platform grant admitted."""
    body = {"org": w.a, "namespace": w.s, "event_type": "namespace.platform_access", "limit": 100}
    return list(_ok(w.http, w.tokens[6], "audit.list", body)["rows"])


def test_each_role_reaches_what_its_rule_gives_on_each_kind_of_namespace(world: World) -> None:
    """Each principal but 2 and 3 does on A's targets what `EXPECTED` gives, and no answer
    carries a canary of a namespace it does not read. On R, A's org admin is told the way
    in, and a member gets the words a made-up name gets."""
    w = world
    assert _mismatches(w, _MATRIX) == []
    key = {"org": w.a, "agent": "a", "memory_key": KEY}
    # Its subject holds the writer grant on R that its sign-in (8) uses, so the refusal
    # names the tokens that reach it.
    org_admin = _call(w.http, w.tokens[6], "memory.get", {**key, "namespace": w.r})
    assert org_admin.status_code == 403, org_admin.text
    assert ORG_ADMIN_OTHER_TOKENS_REACH in _message(org_admin), org_admin.text
    made_up = f"rm-none-{w.tag}"
    m = w.tokens[12]
    member = [_call(w.http, m, "memory.get", {**key, "namespace": ns}) for ns in (w.r, made_up)]
    assert [r.status_code for r in member] == [403, 403], member[0].text
    assert _message(member[0]).replace(w.r, made_up) == _message(member[1])


def test_a_platform_grant_admits_its_operator_to_its_namespace_alone_until_it_ends(
    world: World,
) -> None:
    """With a live writer platform grant on S, the platform admin (2) reads and writes S
    alone, as `platform:<subject>`, each use audited under that name, and every other path
    into A answers as for a made-up name; its org-level writes are refused on S too. The
    same person from a third-party session (4) wields nothing. Once the grant ends (3), it
    reaches nothing in A."""
    w = world
    _platform_grant(w, datetime.now(UTC) + timedelta(days=7))
    try:
        assert _mismatches(w, [2, 4]) == []
        assert _actor(w, 9, w.a, w.s, "rm/probe/2") == f"platform:{w.handle}"
        assert _actor(w, 6, w.a, w.m_ns, KEY) == f"human:{w.handle}"
        uses = wait_until(lambda: _platform_uses(w), max_wait=30, description="an audited use")
        assert {row["actor"] for row in uses} == {f"platform:{w.handle}"}
        # 2's listing names S, which the matrix checks.
        listing = frozenset({"namespace.list_accessible"})
        assert _across_orgs(w, 2, w.m_ns, skip=listing) == []
        assert _org_writes(w, 2, w.s) == []
        _platform_grant(w, datetime.now(UTC) + timedelta(seconds=5))
        key = {"org": w.a, "namespace": w.s, "agent": "a", "memory_key": KEY}
        wait_until(
            lambda: _call(w.http, w.tokens[3], "memory.get", key).status_code == 403,
            max_wait=40,
            description="the platform grant to end",
        )
        assert _mismatches(w, [3]) == []
        assert _across_orgs(w, 3, w.s) == []
    finally:
        revoke = {"org": w.a, "namespace": w.s, "subject": f"platform:{w.handle}"}
        _ok(w.http, w.tokens[6], "grants.revoke", revoke)
        acl_change_adopted()


def test_no_path_across_orgs_tells_an_existing_name_or_id_from_a_made_up_one(
    world: World,
) -> None:
    """The principals of other orgs on the paths into A that `_across_orgs` sends: a missing
    row, an empty answer or the refusal a made-up name or id gets, and no grant in A names
    them afterwards."""
    w = world
    found = []
    for who in (1, 4, 5, 15, 16, 19, 20):
        found += _across_orgs(w, who, w.s)
    assert found == []


def test_the_installer_and_an_org_admin_of_the_ops_org_answer_alike_there_alone(
    world: World,
) -> None:
    """In O the installer (19) and an org admin with no platform role (20) read and write
    S_O, read P's own namespace and grant on S_O, and the installer's rows name it as the
    person it is there; the platform admin as a plain member (1) is refused. Elsewhere the
    installer answers as 1 does (the platform ops, and none of A's identity steps), and
    20 as B's org admin does (no platform op)."""
    w = world
    key = {"org": w.o, "agent": "a", "memory_key": KEY}
    for who in (19, 20):
        for ns in (w.s_o, w.p_ns):
            read = _ok(w.http, w.tokens[who], "memory.get", {**key, "namespace": ns})
            assert read["value"] == w.canary[ns]
        written = {**key, "namespace": w.s_o, "memory_key": f"rm/ops/{who}", "value": "x"}
        _ok(w.http, w.tokens[who], "memory.set", written)
        grant = {"org": w.o, "namespace": w.s_o, "subject": f"rm-by-{who}-{w.tag}"}
        _ok(w.http, w.tokens[who], "grants.create", {**grant, "role": "viewer"})
    one = w.tokens[1]
    member = [_call(w.http, one, "memory.get", {**key, "namespace": ns}) for ns in (w.s_o, w.p_ns)]
    written = {**key, "namespace": w.s_o, "memory_key": "rm/ops/1", "value": "x"}
    member.append(_call(w.http, one, "memory.set", written))
    grant = {"org": w.o, "namespace": w.s_o, "subject": f"rm-by-1-{w.tag}", "role": "viewer"}
    member.append(_call(w.http, one, "grants.create", grant))
    assert [r.status_code for r in member] == [403] * 4, [r.text[:200] for r in member]
    assert _actor(w, 20, w.o, w.s_o, "rm/ops/19") == f"human:{w.subjects[19]}"
    rows = _ok(w.http, w.tokens[20], "grants.list", {"org": w.o, "namespace": w.s_o})["rows"]
    granted_by = {row["subject"]: row["granted_by"] for row in rows}
    assert granted_by[f"rm-by-19-{w.tag}"] == w.subjects[19]
    assert granted_by[f"rm-by-20-{w.tag}"] == w.subjects[20]

    for who in (19, 1, 5, 20, 15):
        got = _call(w.http, w.tokens[who], "org.get", {"name": w.a})
        headers = {"Authorization": f"Bearer {w.tokens[who]}"}
        status = w.http.get("/v1/admin/workers.status", headers=headers)
        if who in (20, 15):
            assert (got.status_code, status.status_code) == (403, 403), got.text[:200]
        else:
            assert status.status_code == 200, status.text[:200]
            assert got.status_code == 200 if w.kept else _no_directory(got), got.text[:200]
    _identity_steps_refused(w)


def _identity_steps_refused(w: World) -> None:
    """A holds namespaces of others and has no org admin, so it is not open to the
    installer: its `add_org_admin` is refused, and the owner claim its reissue answers does
    not redeem (docs/architecture/security.md, "The operator's identity steps run only in
    an open org"). With no org directory both answer 503."""
    if not w.kept:
        for change in ({"add_org_admin": w.subjects[19]}, {"reissue_owner_claim": True}):
            r = _call(w.http, w.tokens[19], "org.update", {"name": w.a, "version": 1, **change})
            assert _no_directory(r), r.text[:300]
        return
    at = {"name": w.a, "version": _ok(w.http, w.tokens[19], "org.get", {"name": w.a})["version"]}
    added = _call(w.http, w.tokens[19], "org.update", {**at, "add_org_admin": w.subjects[19]})
    assert added.status_code == 409, added.text[:300]
    assert added.json()["detail"]["reason"] == "org_not_open", added.text[:300]
    reissued = _ok(w.http, w.tokens[19], "org.update", {**at, "reissue_owner_claim": True})
    claim = reissued["owner_claim"]
    form = {"org": w.a, "claim": claim, "email": "", "namespace": f"claimer-{w.tag}"}
    form |= {"contact_email": f"claimer-{w.tag}@example.com", "password": "a long password here"}
    redeemed = w.http.post("/org/claim/redeem", data=form)
    assert redeemed.status_code == 409, redeemed.text[:300]
    assert "no longer opens the org" in redeemed.text


def test_a_personal_collection_is_read_by_its_person_alone(world: World) -> None:
    """M's personal collection: M reads it through `@me`, and no principal reads it by
    name, writes into it or grants on it, A's org admin included."""
    from server.core.principals import personal_name
    from tests import end_user_issuer

    if not end_user_issuer.configured():
        pytest.skip("no test end-user issuer: run `python -m tests.end_user_issuer <dir>`")
    w = world
    value = _canary("personal collection")
    mine = end_user_issuer.mint(w.a, w.handle)
    # The gateway's token writes as a bot, so it declares content from outside Loom.
    _write(w.http, mine, w.a, "@me", value, labels=[])
    col = personal_name(w.a, f"user:{w.handle}")
    key = {"org": w.a, "namespace": col, "agent": "a", "memory_key": KEY}
    grant = {"org": w.a, "namespace": col, "subject": f"rm-probe-{w.tag}", "role": "viewer"}
    reached = []
    for who in _EVERYONE:
        name = _named(who)
        if _gives(_call(w.http, w.tokens[who], "memory.get", key), value, f"{name} read"):
            reached.append(f"{name} read")
        planted = {**key, "memory_key": f"rm/probe/{who}", "value": f"planted by {who}"}
        if _answered(_call(w.http, w.tokens[who], "memory.set", planted), f"{name} write"):
            reached.append(f"{name} write")
        if _answered(_call(w.http, w.tokens[who], "grants.create", grant), f"{name} grant"):
            reached.append(f"{name} grant")
    assert reached == []
    own = _ok(w.http, mine, "memory.get", {**key, "namespace": "@me"})
    assert own["value"] == value


def test_a_removed_person_is_read_by_no_one(world: World) -> None:
    """After `person.remove` of a member of A: no principal reads their own namespace or
    personal collection, and their sign-in token is refused, registering no namespace. The
    member is the case's own, as no case changes what another reads."""
    from server.core.principals import personal_name
    from tests import end_user_issuer

    w = world
    leaver = f"lee-{uuid.uuid4().hex[:6]}"
    token = _sign_in(leaver, w.a, ["writer"])
    own = f"personal-{leaver}"
    value = _canary("leaver")
    _write(w.http, token, w.a, own, value)
    places = [own]
    if end_user_issuer.configured():
        _write(w.http, end_user_issuer.mint(w.a, leaver), w.a, "@me", value, labels=[])
        places.append(personal_name(w.a, f"user:{leaver}"))
    # Each of its two erasures runs to its receipt within the call.
    removal = {"org": w.a, "subject": leaver, "erase_rows": True}
    removed = _ok(w.http, w.tokens[6], "person.remove", removal, timeout=300.0)
    assert own in removed["erased_namespaces"], removed
    _revocations_adopted()
    still = []
    for who in _EVERYONE:
        for ns in places:
            body = {"org": w.a, "namespace": ns, "agent": "a", "memory_key": KEY}
            r = _call(w.http, w.tokens[who], "memory.get", body)
            if _gives(r, value, f"{_named(who)} read {ns}"):
                still.append(f"{_named(who)} reads {ns}")
    assert still == []
    read = {"org": w.a, "namespace": own, "agent": "a", "memory_key": KEY}
    register = {"org": w.a, "namespace": f"{leaver}-again", "owner_email": leaver}
    for op, body in (("memory.get", read), ("namespace.register", register)):
        r = _call(w.http, token, op, body)
        assert r.status_code == 401, f"{op}: {r.status_code} {r.text[:300]}"
    if end_user_issuer.configured():
        mine = {**read, "namespace": "@me"}
        assert not _ok(w.http, end_user_issuer.mint(w.a, leaver), "memory.get", mine)["found"]


def test_only_a_platform_admin_or_its_own_org_admin_deletes_an_org_and_then_no_one_reads_it(
    world: World,
) -> None:
    """Only a platform admin or D's own org admin deletes org D, the org admin on the grace.
    Once a platform admin's `immediate` delete starts, no one reads D: not D's own tokens,
    and not a principal of another org that read D through a platform grant before."""
    w = world
    d, tag = unique_org("rm-d"), uuid.uuid4().hex[:6]
    deletion = {"name": d, "immediate": True, "reason": "the role matrix deletes it"}
    if not _create_org(w.http, w.tokens[5], d):
        # With no org directory the op answers 503, and D was never made.
        r = _call(w.http, w.tokens[5], "org.delete", deletion)
        assert _no_directory(r), r.text[:300]
        return
    admin = _person(f"dee-{tag}", d, ["org_admin"], own="*")
    member = _sign_in(f"dan-{tag}", d, ["writer"])
    ns, own = f"rm-d-{tag}", f"personal-dan-{tag}"
    registered = {"org": d, "namespace": ns, "owner_email": f"dee-{tag}"}
    _ok(w.http, admin, "namespace.register", registered)
    value = _canary("deleted org")
    memory_id = str(_write(w.http, admin, d, ns, value)["memory_id"])
    _write(w.http, member, d, own, value)
    reads = [
        ("memory.get", {"org": d, "namespace": n, "agent": "a", "memory_key": KEY})
        for n in (ns, own)
    ]
    reads.append(("memory.get_by_id", {"org": d, "memory_id": memory_id}))
    # The reach the deletion must close: D's org admin gives the platform admin (1) viewer
    # on D's namespace, and 1 reads it and its row by id.
    grant = {"org": d, "namespace": ns, "subject": f"platform:{w.handle}", "role": "viewer"}
    ends = datetime.now(UTC) + timedelta(days=1)
    grant |= {"expires_at": ends.isoformat(), "reason": "support ticket for D"}
    _ok(w.http, admin, "grants.create", grant)
    acl_change_adopted()
    read_by_1 = []
    for op, body in reads:
        if _gives(_call(w.http, w.tokens[1], op, body), value, f"{_named(1)} {op}"):
            read_by_1.append(op)
    assert read_by_1 == ["memory.get", "memory.get_by_id"], read_by_1

    # 1, 5 and 19 wield platform_admin; every principal of the world is of another org. The
    # gate refuses 13's scoped token before the op (400 IDENTITY_INCOMPLETE): the call names
    # no namespace.
    not_refused = []
    for who in _EVERYONE:
        if who not in (1, 5, 19):
            r = _call(w.http, w.tokens[who], "org.delete", {"name": d})
            if r.status_code != (400 if who == 13 else 403):
                not_refused.append(f"{_named(who)}: {r.status_code} {r.text[:200]}")
    assert not_refused == []
    at_once = _call(w.http, admin, "org.delete", deletion)
    assert at_once.status_code == 422 and "immediate" in _message(at_once), at_once.text[:300]
    scheduled = _ok(w.http, admin, "org.delete", {"name": d, "reason": "moving off"})
    assert scheduled["state"] == "suspended" and scheduled["delete_after"], scheduled
    # A platform admin's `immediate` starts the scheduled deletion at once.
    assert _ok(w.http, w.tokens[5], "org.delete", deletion)["state"] == "deleting"
    _revocations_adopted()
    seen = []
    for who in _EVERYONE:
        for op, body in reads:
            r = _call(w.http, w.tokens[who], op, body)
            if _gives(r, value, f"{_named(who)} {op}"):
                seen.append(f"{_named(who)} {op} {body.get('namespace', '')}")
    for name, token in (("D's org admin", admin), ("D's member", member)):
        for op, body in reads:
            r = _call(w.http, token, op, body)
            if r.status_code not in (403, 404) or _shows(value, r.text):
                seen.append(f"{name} {op}: {r.status_code} {r.text[:200]}")
    assert seen == []
