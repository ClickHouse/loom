"""A bot's flags against a real server: a token carrying a flag this build does not
enforce is refused 503 `bot_flags_pending` with a 30-second retry before anything is read,
on HTTP and MCP; a grants-only bot grants and revokes for persons up to its maximum role,
its read is answered as a namespace that does not exist, and every other call 403
`grants_only`, each refusal labelled so on its ledger row; a strict bot acting for a
person reads only what that person may read, within its own roles, a repository included;
`public` is no grant subject. The tokens are signed with the secret this process and the
server both read, carrying the claim a bot's row gives them at mint
(`server/auth/bot_flags.py`)."""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.auth.jwt import mint_token  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402


def _token(
    org: str,
    namespaces: list[str],
    *,
    role: str,
    flags: dict[str, Any] | None,
    subject: str = "",
    ns_roles: dict[str, str] | None = None,
) -> str:
    return mint_token(
        subject=subject or f"sa:flagged-{uuid.uuid4().hex[:6]}",
        org=org,
        namespaces=namespaces,
        roles=[] if ns_roles else [role],
        ns_roles=ns_roles,
        ttl_seconds=600,
        bot_flags=flags,
    )


def _post(
    base: str, token: str, op: str, body: dict[str, Any], *, acting_for: str = ""
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    if acting_for:
        headers["X-Loom-On-Behalf-Of"] = acting_for
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body, headers=headers)


def _forbidden(r: httpx.Response, reason: str = "grants_only") -> None:
    assert r.status_code == 403, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["code"], detail.get("reason")) == ("AUTH_INSUFFICIENT", reason), detail


def _body(r: httpx.Response, *names: str) -> tuple[int, str]:
    """The answer with each of `names` and the request id written alike."""
    text = r.text
    for name in names:
        text = text.replace(name, "<name>")
    detail = r.json().get("detail") or {}
    if isinstance(detail, dict) and detail.get("request_id"):
        text = text.replace(str(detail["request_id"]), "<id>")
    return r.status_code, text


def _mcp(base: str, token: str, op: str, arguments: dict[str, Any]) -> httpx.Response:
    call = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}"},
        )


def _written(base: str, org: str, ns: str) -> None:
    """`ns` exists, holding one memory."""
    writer = _token(org, [ns], role="writer", flags=None, subject="sa:bot-flags-writer")
    body = {"org": org, "namespace": ns, "agent": "itest", "memory_key": "fact/1"}
    r = _post(base, writer, "memory.set", {**body, "value": "the launch moved to friday"})
    assert r.status_code == 200, r.text[:300]


def _ledger(
    ch_client: Any, subject: str, ops: tuple[str, ...], want: dict[tuple[str, bool, str], int]
) -> dict[tuple[str, bool, str], int]:
    """The ledger's HTTP rows of `subject` for `ops`, counted by (operation, success, the
    refusal's own label), once they read `want` or 30 s have passed: a row lands after its
    answer."""
    sql = (
        "SELECT operation, success, args['refusal'], count() FROM loom.agent_events"
        " WHERE subject = {subject:String} AND transport = 'http'"
        " AND operation IN {ops:Array(String)} GROUP BY 1, 2, 3"
    )
    deadline = time.monotonic() + 30
    while True:
        rows = ch_client.query(sql, parameters={"subject": subject, "ops": list(ops)})
        got = {(str(op), bool(ok), str(label)): int(n) for op, ok, label, n in rows.result_rows}
        if got == want or time.monotonic() > deadline:
            return got
        time.sleep(1)


def _audited(ch_client: Any, org: str, actor: str, op: str) -> list[dict[str, Any]]:
    """The subjects of `actor`'s audit rows of `op` in `org`, once one has landed or 30 s
    have passed: an op's audit row lands after its answer."""
    sql = (
        "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
        " AND actor = {actor:String} AND event_type = {op:String}"
    )
    deadline = time.monotonic() + 30
    while True:
        ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
        rows = ch_client.query(sql, parameters={"org": org, "actor": actor, "op": op})
        if rows.result_rows or time.monotonic() > deadline:
            return [json.loads(row[0]) for row in rows.result_rows]
        time.sleep(1)


@pytest.mark.parametrize(
    "flags", [{"require_audience": True}, {"read_only": True, "reads_as": ["support"]}]
)
def test_a_flag_this_server_does_not_enforce_is_refused_before_any_read(
    control_plane_url: str, flags: dict[str, Any]
) -> None:
    """Fails when a bot whose flag this build cannot enforce is served, wider than its
    flag allows, or refused in a way a client drops its token for."""
    org, ns = unique_org("bot-flags"), f"team-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    token = _token(org, [ns], role="writer", flags=flags)
    at = {"org": org, "namespace": ns}
    for op, body in (("memory.search", {"query": "launch"}), ("search.query", {"query": "launch"})):
        r = _post(control_plane_url, token, op, {**at, **body})
        assert r.status_code == 503, r.text[:300]
        assert r.headers["Retry-After"] == "30"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
        assert "launch moved" not in r.text
    r = _mcp(control_plane_url, token, "memory.search", {**at, "query": "launch"})
    assert r.status_code == 503 and r.headers["Retry-After"] == "30", r.text[:300]
    data = r.json()["error"]["data"]
    assert (data["code"], data["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        who = c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert who.status_code == 503 and who.headers["Retry-After"] == "30"


def test_a_grants_only_bot_reads_nothing_and_calls_no_other_op(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a grants-only bot's read of a namespace that exists is answered apart from
    one of a namespace that does not, when it is served any call but the grant ops, or when
    a refusal's ledger row leaves out its label (`grants_only_read` for a read,
    `grants_only` for another op)."""
    org, ns, home = unique_org("bot-grants"), f"team-{uuid.uuid4().hex[:6]}", "home"
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    subject = f"sa:granter-{uuid.uuid4().hex[:6]}"
    grants_only = {"grants_only": True, "grants_only_max_role": "viewer"}
    granter = _token(org, [home], role="admin", flags=grants_only, subject=subject)
    plain = _token(org, [home], role="admin", flags=None, subject=subject)

    def answer(token: str, namespace: str) -> tuple[int, str]:
        r = _post(
            control_plane_url,
            token,
            "memory.search",
            {"org": org, "namespace": namespace, "query": "launch"},
        )
        return r.status_code, r.text.replace(namespace, "<ns>")

    read = answer(granter, ns)
    assert read[0] == 403 and "launch moved" not in read[1]
    assert read == answer(granter, missing) == answer(plain, missing)
    assert "grants_only" not in read[1] and "refused_instead" not in read[1]
    mcp = _mcp(
        control_plane_url, granter, "memory.search", {"org": org, "namespace": ns, "query": "x"}
    )
    assert "launch moved" not in mcp.text and "grants_only" not in mcp.text

    _forbidden(_post(control_plane_url, granter, "ops.capabilities", {}))
    access = {"org": org, "namespace": ns, "classification": "restricted", "join_policy": "closed"}
    _forbidden(_post(control_plane_url, granter, "code.repo.set_access", access))
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        headers = {"Authorization": f"Bearer {granter}"}
        download = c.get(
            "/v1/knowledge.download",
            params={"org": org, "namespace": ns, "source_uri": "doc:1"},
            headers=headers,
        )
        who = c.get("/v1/whoami", headers=headers).json()
    assert download.status_code == 403
    assert download.json()["detail"]["reason"] == "grants_only"
    assert who["bot_flags"] == "enforced"
    assert who["flags"]["grants_only"] is True and "delegation" not in who["flags"]
    assert "acting_for_mode" not in who
    # The plain token's refusal, under the same subject, carries no label of its own.
    want = {
        ("memory.search", False, "grants_only_read"): 2,
        ("memory.search", False, ""): 1,
        ("ops.capabilities", False, "grants_only"): 1,
        ("code.repo.set_access", False, "grants_only"): 1,
    }
    ops = ("memory.search", "ops.capabilities", "code.repo.set_access")
    assert _ledger(ch_client, subject, ops, want) == want


def test_a_grants_only_bot_grants_and_revokes_for_persons_up_to_its_maximum(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a grants-only bot grants above its maximum, grants a principal that is no
    person, takes a grant wider than it may give, such as an admin's, or leaves a grant it
    gives out of the audit log."""
    org, ns = unique_org("bot-grants"), f"team-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    person, owner = f"p-{uuid.uuid4().hex[:6]}@example.com", "owner@example.com"
    admin = _token(org, [ns], role="admin", flags=None, subject="sa:bot-flags-admin")
    granter = _token(
        org, [ns], role="admin", flags={"grants_only": True}, subject="sa:bot-flags-granter"
    )
    at = {"org": org, "namespace": ns}
    r = _post(control_plane_url, admin, "grants.create", {**at, "subject": owner, "role": "admin"})
    assert r.status_code == 200, r.text[:300]

    r = _post(
        control_plane_url, granter, "grants.create", {**at, "subject": person, "role": "viewer"}
    )
    assert r.status_code == 200, r.text[:300]
    audited = _audited(ch_client, org, "sa:bot-flags-granter", "grants.create")
    assert (ns, person, "viewer") in {
        (a.get("namespace"), a.get("subject"), a.get("role")) for a in audited
    }, audited
    listed = _post(control_plane_url, granter, "grants.list", at)
    assert listed.status_code == 200, listed.text[:300]
    assert person in {str(g.get("subject")) for g in listed.json()["rows"]}
    r = _post(control_plane_url, granter, "grants.revoke", {**at, "subject": person})
    assert r.status_code == 200 and r.json()["revoked"] is True, r.text[:300]

    for subject, role in (
        (person, "writer"),
        ("group:eng", "viewer"),
        ("everyone", "viewer"),
        ("public", "viewer"),
        ("agent:helper", "viewer"),
        ("sa:other", "viewer"),
    ):
        body = {**at, "subject": subject, "role": role}
        _forbidden(_post(control_plane_url, granter, "grants.create", body))
    for subject in (owner, "group:eng"):
        _forbidden(_post(control_plane_url, granter, "grants.revoke", {**at, "subject": subject}))
    held = _post(control_plane_url, admin, "grants.list", at).json()["rows"]
    assert {(g["subject"], g["role"]) for g in held if g["subject"] == owner} == {(owner, "admin")}


def test_a_grants_only_bot_takes_no_part_in_the_person_erasure(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a grants-only bot previews, requests or exports a person's erasure, is
    refused in words that tell a namespace that exists from one that does not, or is
    refused past the bot-flag gate: each call leaves one refused ledger row labelled
    `grants_only`, and none a served one."""
    org, ns = unique_org("bot-erasure"), f"team-{uuid.uuid4().hex[:6]}"
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    subject = f"sa:granter-{uuid.uuid4().hex[:6]}"
    granter = _token(org, ["*"], role="admin", flags={"grants_only": True}, subject=subject)
    admin = _token(org, [ns], role="admin", flags=None, subject="sa:bot-flags-admin")
    before = _post(control_plane_url, admin, "erasure.list", {"org": org})
    bodies: dict[str, list[tuple[int, str]]] = {}
    for name in (ns, missing):
        calls = (
            (
                "erasure.speaker_preview",
                {
                    "org": org,
                    "namespaces": [name],
                    "identifiers": {"emails": ["p@example.com"]},
                },
            ),
            (
                "erasure.request",
                {
                    "org": org,
                    "scope_type": "speaker",
                    "scope_value": json.dumps(
                        {"namespaces": [name], "identifiers": {"emails": ["p@example.com"]}}
                    ),
                    "preview_sha256": "0" * 64,
                    "requester": "sa:granter",
                },
            ),
            (
                "erasure.export",
                {"org": org, "scope_type": "namespace", "scope_value": name, "requester": "x"},
            ),
        )
        for op, body in calls:
            r = _post(control_plane_url, granter, op, body)
            _forbidden(r)
            assert r.json()["detail"]["message"] == f"{op} is not open to a grants-only bot"
            bodies.setdefault(op, []).append(_body(r, name))
    # Each answer is the same whichever namespace it names, the request id aside.
    assert all(existing == absent for existing, absent in bodies.values()), bodies
    after = _post(control_plane_url, admin, "erasure.list", {"org": org})
    assert after.status_code == before.status_code
    if after.status_code == 200:
        assert after.json() == before.json()
    ops = ("erasure.speaker_preview", "erasure.request", "erasure.export")
    want = {(op, False, "grants_only"): 2 for op in ops}
    assert _ledger(ch_client, subject, ops, want) == want


def test_a_strict_bot_reads_for_a_person_only_what_the_person_may_read(
    control_plane_url: str,
) -> None:
    """Fails when a strict bot acting for a person reads a namespace its roles name but the
    person holds no grant on, answers it apart from a missing namespace, or keeps reading
    once the person's grant is revoked; an attribution bot reads it by its own roles."""
    org = unique_org("bot-strict")
    a, r_ns = f"a-{uuid.uuid4().hex[:6]}", f"r-{uuid.uuid4().hex[:6]}"
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    for ns in (a, r_ns):
        _written(control_plane_url, org, ns)
    person = f"p-{uuid.uuid4().hex[:6]}@example.com"
    admin = _token(org, [a], role="admin", flags=None, subject="sa:bot-flags-admin")
    granted = {"org": org, "namespace": a, "subject": person, "role": "viewer"}
    assert _post(control_plane_url, admin, "grants.create", granted).status_code == 200
    ceiling = {a: "viewer", r_ns: "viewer"}
    strict = _token(
        org,
        [a, r_ns],
        role="viewer",
        flags={"acting_for": "strict"},
        subject="gateway",
        ns_roles=ceiling,
    )
    attribution = _token(
        org, [a, r_ns], role="viewer", flags=None, subject="gateway", ns_roles=ceiling
    )
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        who = c.get(
            "/v1/whoami",
            headers={"Authorization": f"Bearer {strict}", "X-Loom-On-Behalf-Of": person},
        ).json()
    if who.get("effective_subject") != person:
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    assert who["acting_for_mode"] == "strict"
    assert sorted(c["namespace"] for c in who["ceiling"]) == sorted(ceiling)
    assert {c["role"] for c in who["ceiling"]} == {"viewer"}

    def search(token: str, ns: str) -> httpx.Response:
        body = {"org": org, "namespace": ns, "query": "launch"}
        return _post(control_plane_url, token, "memory.search", body, acting_for=person)

    assert search(strict, a).status_code == 200, search(strict, a).text[:300]
    refused = search(strict, r_ns)
    assert refused.status_code == 403 and "launch moved" not in refused.text
    assert _body(refused, r_ns) == _body(search(strict, missing), missing)
    assert search(attribution, r_ns).status_code == 200

    revoked = {"org": org, "namespace": a, "subject": person}
    assert _post(control_plane_url, admin, "grants.revoke", revoked).status_code == 200
    deadline = time.monotonic() + 60
    while search(strict, a).status_code == 200 and time.monotonic() < deadline:
        time.sleep(2)  # until the person's grant read past its cache says it is gone
    assert search(strict, a).status_code == 403


async def test_a_strict_bot_reads_a_repository_only_within_the_persons_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a strict bot acting for a person, its roles naming each repository below,
    reads one that person may not, or is refused one in other words than a namespace that
    does not exist: an org-readable repository is read with no grant; a standard one the
    person has not joined, and a restricted one they hold no direct grant on, answer as
    missing, with no hint about joining; a direct grant admits the restricted one; and an
    org-readable one answers as missing once neither its entry nor
    `LOOM_CODE_ORG_READABLE` makes it so. The gate runs in this process on the
    deployment's grant store, with the repositories as the deployment's entries."""
    from datetime import UTC, datetime

    from server.auth import gateway
    from server.auth.authz import check_authorized
    from server.auth.bot_flags import BotFlags
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.settings import settings
    from tests.integration import _in_process
    from tests.integration._resources import grant_rows

    org, tag = unique_org("bot-strict-code"), uuid.uuid4().hex[:6]
    readable, standard, restricted = (f"code-{kind}-{tag}" for kind in ("a", "b", "s"))
    missing = f"code-nope-{tag}"
    granted, ungranted, bot = f"pat-{tag}", f"lee-{tag}", f"sa:strict-{tag}"

    def entries(org_readable: bool) -> str:
        reach = (
            (readable, {"org_readable": org_readable}),
            (standard, {}),
            (restricted, {"classification": "restricted"}),
        )
        return json.dumps(
            [{"org": org, "namespace": ns, "repo": f"example/{ns}", **e} for ns, e in reach]
        )

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(settings, "code_org_readable", False)
    monkeypatch.setattr(settings, "code_repos_json", entries(True))
    monkeypatch.setattr(settings, "trusted_callers", bot)
    repositories = (readable, standard, restricted)
    token = AuthInfo(
        subject=bot,
        org=org,
        namespaces=repositories,
        roles=(),
        ns_roles=tuple((ns, "viewer") for ns in repositories),
        is_service_account=True,
        bot_flags=BotFlags(acting_for="strict"),
    )

    async def refusal(person: str, namespace: str) -> str | None:
        """The gate's refusal of the bot's read for `person`, the namespace's name blanked;
        None when it is admitted."""
        acting = gateway.effective_auth(token, person)
        try:
            await check_authorized(acting, Role.VIEWER, org, namespace)
        except PermissionError as e:
            return str(e).replace(namespace, "<ns>")
        return None

    async with _in_process.stores() as ch:
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        direct = {
            "org": org,
            "namespace": restricted,
            "subject": granted,
            "role": "viewer",
            "granted_at": now,
            "granted_by": "ops",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
        await grant_rows(ch, [direct])
        gone = await refusal(ungranted, missing)
        assert gone is not None and "join" not in gone.lower(), gone
        assert await refusal(ungranted, readable) is None
        assert await refusal(ungranted, standard) == gone
        assert await refusal(ungranted, restricted) == gone
        assert await refusal(granted, restricted) is None
        monkeypatch.setattr(settings, "code_repos_json", entries(False))
        assert await refusal(ungranted, readable) == gone


def test_the_fleet_reports_bot_flags_enforced(control_plane_url: str) -> None:
    org = unique_org("bot-caps")
    r = _post(
        control_plane_url, _token(org, ["*"], role="viewer", flags=None), "ops.capabilities", {}
    )
    assert r.status_code == 200, r.text[:300]
    assert r.json()["bot_flags"] == "enforced"


def test_public_is_no_grant_subject(control_plane_url: str) -> None:
    """Fails when a grant is written under the reserved subject `public`."""
    org, ns = unique_org("bot-public"), f"team-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    admin = _token(org, [ns], role="admin", flags=None, subject="sa:bot-flags-admin")
    for subject in ("public", "Public"):
        r = _post(
            control_plane_url,
            admin,
            "grants.create",
            {"org": org, "namespace": ns, "subject": subject, "role": "viewer"},
        )
        assert r.status_code == 422, r.text[:300]
        assert r.json()["detail"]["reason"] == "public_reserved"
    listed = _post(control_plane_url, admin, "grants.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text[:300]
    assert "public" not in {str(g.get("subject", "")).lower() for g in listed.json()["rows"]}
