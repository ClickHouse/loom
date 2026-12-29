"""`compliance.export` and `POST /v1/compliance/pack` against a live server: the default
plan, a pack that verifies offline, the export's row and audit row naming the manifest's
digest, the audit file against the `audit.list` pages of the window, the read files of an
org admin who reads a collection only through a viewer grant, the same with the platform
role beside it, and the refusals of a window too wide, of another org's admin (as for an org
nobody registered) and of a namespace's admin or viewer. The role cases need a server that
enforces auth: with auth off the pack route plans for any caller. CI runs the file in its
auth-on step."""

from __future__ import annotations

import functools
import hashlib
import io
import json
import sys
import uuid
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from loom.compliance_verify import verify_pack  # noqa: E402

from server.insights.app.compliance_sections import project  # noqa: E402
from server.insights.domain.compliance import SCOPE_STATEMENT  # noqa: E402
from tests.integration import _in_process  # noqa: E402
from tests.integration._eventually import acl_change_adopted, wait_until  # noqa: E402
from tests.integration._resources import seed_namespaces, unique_org  # noqa: E402

ORG = unique_org("evidence")
OTHER_ORG = unique_org("evidence-other")
AUDIT_ORG = unique_org("evidence-audit")
SHAPE_ORG = unique_org("evidence-shape")
_RECEIPT_COLUMNS = [
    "ts",
    "org",
    "namespace",
    "kind",
    "item_key",
    "operation",
    "request_id",
    "actor",
    "bot",
    "person",
    "audience",
    "source_id",
    "leg",
    "credential_mode",
]
# How long the server may take to read the key `audit_key` made: past one keyring refresh.
KEY_WAIT_S = 90.0
Mint = Callable[..., str]
# The org of `org_shape`, made once per server (`mint_test_token` and `ch_client` are
# function-scoped): its names and its admins' subjects, never a token. The files that
# share it run in random order in a session longer than a token's ten minutes.
_SHAPES: dict[str, dict[str, str]] = {}


@pytest.fixture(scope="module", autouse=True)
def audit_key(control_plane_url: str) -> None:
    """The deployment's audit key, made in this process as the credential upkeep worker's
    first pass makes it: the server under test runs no workers. `keep=None` blanks no
    retired key's private part, since this process cannot tell which key the governance
    journal still signs with. Nothing changes once a key is active. The private part is
    sealed under `LOOM_SEALING_SECRET`, so this process and the server must share it for
    the server to sign with the key."""
    from server.core import audit_keys

    _in_process.run(functools.partial(audit_keys.ensure, keep=None))


@pytest.fixture
def tokens(mint_test_token: Mint) -> dict[str, str]:
    def mint(org: str, namespaces: list[str], role: str, subject: str) -> str:
        return mint_test_token(org=org, namespaces=namespaces, roles=[role], subject=subject)

    return {
        "org_admin": mint(ORG, ["*"], "org_admin", "evidence-admin@example.com"),
        "platform": mint_test_token(
            org=ORG,
            namespaces=["*"],
            roles=["org_admin", "platform_admin"],
            subject="evidence-platform@example.com",
        ),
        "other_org": mint(OTHER_ORG, ["*"], "org_admin", "other-admin@example.com"),
        "ns_admin": mint(ORG, ["team"], "admin", "ns-admin@example.com"),
        "viewer": mint(ORG, ["team"], "viewer", "viewer@example.com"),
    }


def _window(days: int = 7) -> dict[str, str]:
    until = datetime.now(UTC) + timedelta(hours=1)
    return {"since": (until - timedelta(days=days)).isoformat(), "until": until.isoformat()}


def _post(base_url: str, token: str, path: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base_url}{path}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120.0,
    )


def _plan(base_url: str, token: str, body: dict[str, Any]) -> httpx.Response:
    """The plan, once the server's audit key opens (a server that read the table before
    `audit_key` made the key reads it again at its next keyring refresh)."""

    def answered() -> httpx.Response | None:
        r = _post(base_url, token, "/v1/compliance.export", body)
        detail = r.json().get("detail") if r.status_code == 503 else None
        waiting = isinstance(detail, dict) and detail.get("reason") == "evidence_unavailable"
        return None if waiting and "audit key" in str(detail.get("message")) else r

    return wait_until(answered, max_wait=KEY_WAIT_S, interval=2.0, description="an audit key")


def _export(
    base_url: str, token: str, body: dict[str, Any], tmp_path: Path
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The pack the plan of `body` streams, verified offline: its manifest and its files."""
    planned = _plan(base_url, token, body)
    assert planned.status_code == 200, planned.text
    stream = planned.json()["stream"]
    pack = _post(base_url, token, stream["path"], stream["body"])
    assert pack.status_code == 200, pack.text[:500]
    path = tmp_path / "pack.zip"
    path.write_bytes(pack.content)
    result = verify_pack(str(path))
    assert result.code == 0, result.message
    with zipfile.ZipFile(path) as z:
        files = {name: z.read(name) for name in z.namelist()}
    return json.loads(files["manifest.json"]), files


def _rows(raw: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in raw.splitlines()]


def test_the_default_plan_names_every_section_and_its_pack_verifies(
    control_plane_url: str, ch_client: Any, tokens: dict[str, str], tmp_path: Path
) -> None:
    planned = _plan(control_plane_url, tokens["org_admin"], {"org": ORG, **_window()})
    assert planned.status_code == 200, planned.text
    plan = planned.json()
    assert [s["section"] for s in plan["sections"]] == [
        "audit",
        "reads_summary",
        "erasures",
        "grants",
        "bots",
        "credentials",
        "governance",
        "residency",
    ]
    assert plan["role"] == "org_admin" and plan["scope"] == "caller_reach"
    assert plan["stream"]["path"] == "/v1/compliance/pack"

    pack = _post(
        control_plane_url, tokens["org_admin"], plan["stream"]["path"], plan["stream"]["body"]
    )
    assert pack.status_code == 200, pack.text[:500]
    assert pack.headers["content-type"] == "application/zip"
    path = tmp_path / "pack.zip"
    path.write_bytes(pack.content)
    result = verify_pack(str(path))
    assert result.code == 0, result.message
    with zipfile.ZipFile(io.BytesIO(pack.content)) as z:
        assert z.namelist() == [
            "audit.jsonl",
            "reads_summary.jsonl",
            "erasures.jsonl",
            "grants.jsonl",
            "bots.jsonl",
            "credentials.jsonl",
            "governance.jsonl",
            "residency.jsonl",
            "manifest.json",
            "manifest.sig",
        ]
        manifest_raw = z.read("manifest.json")
    manifest = json.loads(manifest_raw)
    digest = hashlib.sha256(manifest_raw).hexdigest()
    assert manifest["org"] == ORG and manifest["role"] == "org_admin"

    def done() -> dict[str, Any] | None:
        rows = ch_client.query(
            "SELECT state, manifest_sha256, key_id FROM loom.compliance_exports FINAL"
            " WHERE org = {org:String} AND manifest_sha256 = {digest:String}",
            parameters={"org": ORG, "digest": digest},
        ).named_results()
        return next(iter(rows), None)

    row = wait_until(done, description="the export's done row")
    assert (row["state"], row["key_id"]) == ("done", manifest["key_id"])

    def audited() -> list[dict[str, Any]]:
        rows = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'compliance.exported' AND position(subject, {digest:String}) > 0",
            parameters={"org": ORG, "digest": digest},
        ).named_results()
        return list(rows)

    [exported] = wait_until(audited, description="the compliance.exported row")
    assert json.loads(exported["subject"])["manifest_sha256"] == digest


def test_an_org_admin_who_is_a_platform_admin_exports_an_org_admins_pack(
    control_plane_url: str, tokens: dict[str, str], tmp_path: Path
) -> None:
    """A token holding org_admin and platform_admin gets the org admin's pack: its role and
    sentence, and no file of the deployment's own."""
    body = {"org": ORG, **_window(1)}
    manifest, files = _export(control_plane_url, tokens["platform"], body, tmp_path)
    assert (manifest["role"], manifest["scope_statement"]) == ("org_admin", SCOPE_STATEMENT)
    assert list(files) == [
        "audit.jsonl",
        "reads_summary.jsonl",
        "erasures.jsonl",
        "grants.jsonl",
        "bots.jsonl",
        "credentials.jsonl",
        "governance.jsonl",
        "residency.jsonl",
        "manifest.json",
        "manifest.sig",
    ]


def _at(row: dict[str, Any]) -> dict[str, Any]:
    """`row` with its time parsed, so two spellings of one instant compare equal."""
    ts = datetime.fromisoformat(row["ts"])
    return {**row, "ts": ts if ts.tzinfo else ts.replace(tzinfo=UTC)}


def test_the_audit_file_holds_the_audit_list_pages_of_the_window(
    control_plane_url: str, ch_client: Any, mint_test_token: Mint, tmp_path: Path
) -> None:
    """`audit.jsonl` is what `audit.list` pages answer the same caller over the pack's
    window, in the same order, each row projected through the audit allowlist."""
    token = mint_test_token(org=AUDIT_ORG, roles=["org_admin"], subject="audit-admin@example.com")
    now = datetime.now(UTC).replace(tzinfo=None)
    columns = ["ts", "event_type", "org", "namespace", "actor", "subject", "request_id"]
    seeded = [
        [
            now - timedelta(minutes=n + 1),
            ("memory.set", "memory.delete")[n % 2],
            AUDIT_ORG,
            f"team-{'ab'[n % 2]}",
            "writer@example.com",
            json.dumps({"n": n}),
            f"req-audit-{n}",
        ]
        for n in range(5)
    ]
    ch_client.insert("loom.audit_log", seeded, column_names=columns)
    manifest, files = _export(
        control_plane_url, token, {"org": AUDIT_ORG, "sections": ["audit"], **_window(1)}, tmp_path
    )
    listed: list[dict[str, Any]] = []
    cursor = None
    while True:
        body = {"org": AUDIT_ORG, **manifest["window"], "limit": 2}
        page = _post(control_plane_url, token, "/v1/audit.list", {**body, "cursor": cursor})
        assert page.status_code == 200, page.text
        listed += page.json()["rows"]
        cursor = page.json().get("next_cursor")
        if not cursor:
            break
    exported = _rows(files["audit.jsonl"])
    assert [_at(r) for r in exported] == [_at(project("audit", r)) for r in listed]
    assert {r["request_id"] for r in exported} >= {f"req-audit-{n}" for n in range(5)}


def _receipt(namespace: str, n: int, **values: Any) -> list[Any]:
    """Receipt `n` of `namespace`, `n + 1` minutes old, as its table's columns."""
    row = {
        "ts": datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=n + 1),
        "org": SHAPE_ORG,
        "namespace": namespace,
        "kind": "memory",
        "item_key": f"k{n}",
        "operation": "memory.search",
        "request_id": f"req-{namespace}-{n}",
        "actor": "reader@example.com",
        "bot": "",
        "person": "",
        "audience": [],
        "source_id": "",
        "leg": "indexed",
        "credential_mode": "",
        **values,
    }
    return [row[c] for c in _RECEIPT_COLUMNS]


@pytest.fixture
def org_shape(control_plane_url: str, ch_client: Any, mint_test_token: Mint) -> dict[str, str]:
    """An org whose admin holds only a viewer grant on collection c1, which another admin
    made; c1 and an ordinary namespace each hold read receipts of the last minutes, and a
    mirror and a code store one private receipt each; its bot holds a role on the ordinary
    namespace and one on a restricted namespace that neither admin holds a grant on. The
    org is made once per server; each test gets a fresh token of its admin (`org_admin`)
    and of an org admin who also holds the platform role (`platform`)."""
    if control_plane_url not in _SHAPES:
        _SHAPES[control_plane_url] = _made_shape(control_plane_url, ch_client, mint_test_token)
    shape = _SHAPES[control_plane_url]
    return {
        **shape,
        "org_admin": mint_test_token(
            org=SHAPE_ORG, roles=["org_admin"], subject=shape["admin_subject"]
        ),
        "platform": mint_test_token(
            org=SHAPE_ORG,
            roles=["org_admin", "platform_admin"],
            subject=shape["platform_subject"],
        ),
    }


def _made_shape(control_plane_url: str, ch_client: Any, mint_test_token: Mint) -> dict[str, str]:
    """The org of `org_shape`, made: its collection c1, its namespace `team`, its restricted
    namespace `vault`, its bot and the subjects of its two admins. The directory rows are
    written before any request names the org, so its first snapshot holds them."""
    tag = uuid.uuid4().hex[:6]
    shape = {
        "c1": f"col-c1-{tag}",
        "team": f"team-{tag}",
        "vault": f"vault-{tag}",
        "bot": f"shapebot{tag}",
        "admin_subject": f"shape-admin-{tag}",
        "platform_subject": f"shape-platform-{tag}",
    }
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    seed_namespaces(
        ch_client,
        [
            {
                "org": SHAPE_ORG,
                "namespace": shape[name],
                "owner_email": "ops@example.com",
                "description": "",
                "active": True,
                "visibility": "private",
                "classification": classification,
                "created_at": now,
                "updated_at": now,
            }
            for name, classification in (("team", "standard"), ("vault", "restricted"))
        ],
    )
    operator = mint_test_token(org=SHAPE_ORG, roles=["platform_admin"], subject=f"shape-ops-{tag}")
    bot = {
        "name": shape["bot"],
        "org": SHAPE_ORG,
        "namespace_roles": [f"{shape['team']}=viewer", f"{shape['vault']}=viewer"],
        "generate_key": True,
    }
    made = _post(control_plane_url, operator, "/v1/admin/bots.create", bot)
    assert made.status_code == 200, made.text
    owner = mint_test_token(
        org=SHAPE_ORG, roles=["writer", "admin", "org_admin"], subject=f"shape-owner-{tag}"
    )
    viewer = {"namespace": shape["c1"], "subject": shape["admin_subject"], "role": "viewer"}
    for op, body in (
        ("collection.create", {"namespace": shape["c1"]}),
        ("grants.create", viewer),
    ):
        made = _post(control_plane_url, owner, f"/v1/{op}", {"org": SHAPE_ORG, **body})
        assert made.status_code == 200, (op, made.text)
    acl_change_adopted()
    receipts = [
        _receipt(shape["team"], 0),
        _receipt(shape["team"], 1),
        _receipt(shape["team"], 2, operation="knowledge.get", person="cy@example.com"),
        _receipt(shape["c1"], 3),
        _receipt(shape["c1"], 4, leg="live"),
    ]
    ch_client.insert("loom.read_receipts", receipts, column_names=_RECEIPT_COLUMNS)
    mirror, code_store = f"acl-{uuid.uuid4().hex[:24]}", f"crs-{uuid.uuid4().hex[:24]}"
    private = [_receipt(mirror, 5, leg="live"), _receipt(code_store, 6)]
    ch_client.insert("loom.read_receipts_private", private, column_names=_RECEIPT_COLUMNS)
    return shape


@pytest.mark.parametrize("who", ["org_admin", "platform"])
def test_the_read_files_hold_the_namespaces_the_callers_receipts_scope_holds(
    control_plane_url: str, org_shape: dict[str, str], tmp_path: Path, who: str
) -> None:
    """For an org admin, with or without the platform role, the summary and the receipts
    name the same namespaces and the summary counts the receipts by day, namespace,
    operation, bot, leg and person. The org admin reads c1 only through a viewer grant, so
    neither file holds a receipt of it, and neither file nor the `audit.reads` page holds
    the private receipts of the mirror and the code store."""
    body = {"org": SHAPE_ORG, "sections": ["reads_summary"], "read_rows": True, **_window(1)}
    _, files = _export(control_plane_url, org_shape[who], body, tmp_path)
    summary, reads = _rows(files["reads_summary.jsonl"]), _rows(files["reads.jsonl"])
    namespaces = {r["namespace"] for r in reads}
    assert {g["namespace"] for g in summary} == namespaces
    group = ("namespace", "operation", "bot", "leg", "person")
    counted = Counter((r["ts"][:10], *(r[k] for k in group)) for r in reads)
    assert {(g["day"], *(g[k] for k in group)): g["receipts"] for g in summary} == counted
    assert org_shape["team"] in namespaces
    assert org_shape["c1"] not in namespaces
    page = _post(control_plane_url, org_shape[who], "/v1/audit.reads", {"org": SHAPE_ORG})
    assert page.status_code == 200, page.text
    shown = sorted(r["namespace"] for r in page.json()["rows"] if r["store"] == "private")
    assert shown == []
    labels = {"mirror", "private"}
    assert sorted(g["namespace"] for g in summary if g["namespace"] in labels) == shown


def test_a_window_too_wide_is_refused_by_the_plan_and_the_route(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    body = {"org": ORG, **_window(367)}
    for path in ("/v1/compliance.export", "/v1/compliance/pack"):
        refused = _post(control_plane_url, tokens["org_admin"], path, body)
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["reason"] == "window_too_wide" and detail["max_days"] == 366


def test_compliance_export_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's admin naming the org gets, from the plan and the route, the answer an
    org nobody registered gets, and no plan or pack of it."""
    nobody = unique_org("evidence-none")
    for path in ("/v1/compliance.export", "/v1/compliance/pack"):
        real = _post(control_plane_url, tokens["other_org"], path, {"org": ORG, **_window()})
        missing = _post(control_plane_url, tokens["other_org"], path, {"org": nobody, **_window()})
        assert real.status_code == missing.status_code == 403, (path, real.text, missing.text)
        assert real.json()["detail"]["code"] == missing.json()["detail"]["code"]
        assert real.headers.get("content-type", "").startswith("application/json")


@pytest.mark.parametrize("who", ["ns_admin", "viewer"])
def test_a_caller_without_the_orgs_admin_is_refused(
    control_plane_url: str, tokens: dict[str, str], who: str
) -> None:
    body = {"org": ORG, **_window()}
    for path in ("/v1/compliance.export", "/v1/compliance/pack"):
        refused = _post(control_plane_url, tokens[who], path, body)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        assert refused.headers.get("content-type", "").startswith("application/json")
