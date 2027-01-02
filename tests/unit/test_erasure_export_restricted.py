"""`erasure.export`: who may export what (a namespace export is authorized against the
namespace itself; a subject export excludes the restricted namespaces the caller may not
read), and the reads behind each section, the conversation sections' byte budget,
labelling and audit included."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.ch_params import fits
from server.core.errors import AuthInsufficientError
from server.erasure.api.erasure import ErasureExportInput
from server.erasure.app import handlers as h
from server.erasure.store import exports as store_exports
from server.erasure.store.exports import Shown
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, ddl, run
from tests.unit.grant_maps import install_grant_map
from tests.unit.memory_rows import CONTENT_KEY, sealed

ORG, PRIV, STD = "clickhouse", "tracker-ops-restricted", "support-bot"
# The handler's memory and audit reads, which the `exports` fixture replaces.
_EXPORT_MEMORY = h._export_memory
_EXPORT_MEMORY_RECORDS = h._export_memory_records
_EXPORT_AUDIT_LOG = h._export_audit_log


@pytest.fixture
def exports(monkeypatch):
    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown, after=None):
        rows = [{"namespace": STD, "value": "ok"}, {"namespace": PRIV, "value": "SECRET"}]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, None

    async def _empty(org, scope_type, scope_value, *, limit, shown, after=None, **_k):
        return [], None

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h, "_export_memory_records", _empty)
    monkeypatch.setattr(h, "_export_knowledge", _empty)

    async def _no_turns(*_a, **_k):
        return [], False

    async def _no_threads(*_a, **_k):
        return []

    monkeypatch.setattr(h.erasure_exports, "export_conversations", _no_turns)
    monkeypatch.setattr(h.erasure_exports, "export_conversation_threads", _no_threads)
    monkeypatch.setattr(h, "_export_agent_events", _empty)
    monkeypatch.setattr(h, "_export_audit_log", _empty)

    async def _no_receipts(x, after):
        return [], None

    monkeypatch.setattr(h, "_receipts_page", _no_receipts)

    async def _emit(**kw):
        return "h"

    monkeypatch.setattr(h.audit, "emit", _emit)
    import server.code.domain.index.repos as repos

    monkeypatch.setattr(repos, "configured_repos", list)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({PRIV}))
    grants = {}

    async def _grant(org, ns, subject):
        return grants.get((org, ns, subject))

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    install_grant_map(monkeypatch, grants)
    yield grants
    nc.reset()
    set_current_auth(None)


def _admin(*names, role=Role.ADMIN):
    return AuthInfo(
        subject="ops@x",
        org=ORG,
        namespaces=tuple(names),
        roles=(role,),
        is_service_account=False,
    )


@pytest.mark.asyncio
async def test_namespace_export_of_a_restricted_namespace_needs_the_two_factors(exports) -> None:
    set_current_auth(_admin("*"))
    with pytest.raises(AuthInsufficientError):
        await h.handle_erasure_export(
            ErasureExportInput(org=ORG, scope_type="namespace", scope_value=PRIV, requester="ops@x")
        )
    exports[(ORG, PRIV, "ops@x")] = Role.ADMIN
    set_current_auth(_admin(PRIV))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=PRIV, requester="ops@x")
    )
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_subject_export_drops_unreadable_restricted_rows(exports) -> None:
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    rows = out.memory.rows
    assert [r["namespace"] for r in rows] == [STD] and out.counts["memory"] == 1
    exports[(ORG, PRIV, "ops@x")] = Role.VIEWER
    set_current_auth(_admin(PRIV, role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_a_subject_export_leaves_out_a_repository_an_org_admins_reach_does_not_cover(
    exports, monkeypatch
) -> None:
    """An org admin signed in itself reads the org by its reach, which covers no
    repository: its user export leaves out a repository's rows unless its claim, a grant
    or org-wide readability admits it there. A `*` claim reads it."""
    import server.code.domain.index.repos as repos
    from tests.unit.code_fixtures import repo_config

    closed = repo_config(org=ORG, namespace="code-closed", repo="acme/closed")
    monkeypatch.setattr(repos, "config_entries", lambda: [closed])
    monkeypatch.setattr(
        repos, "config_entry", lambda o, ns: closed if (o, ns) == (ORG, "code-closed") else None
    )

    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown, after=None):
        rows = [{"namespace": STD, "value": "ok"}, {"namespace": "code-closed", "value": "X"}]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, None

    monkeypatch.setattr(h, "_export_memory", _mem)
    export = ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    set_current_auth(_admin("ops", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(export)
    assert [r["namespace"] for r in out.memory.rows] == [STD]
    exports[(ORG, "code-closed", "ops@x")] = Role.VIEWER  # a grant admits it
    set_current_auth(_admin("ops", "code-closed", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(export)
    assert [r["namespace"] for r in out.memory.rows] == [STD, "code-closed"]
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(export)
    assert [r["namespace"] for r in out.memory.rows] == [STD, "code-closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "scope_type", "scope_value", "left_out"),
    [
        ("stranger", "user_id", "u1", True),
        ("stranger", "namespace_list", f'["{STD}", "payroll"]', True),
        ("stranger", "namespace", "-", True),
        ("holder", "user_id", "u1", False),
        ("holder", "namespace_list", f'["{STD}", "payroll"]', False),
        ("off", "user_id", "u1", False),
        ("off", "namespace_list", f'["{STD}", "payroll"]', False),
        ("off", "namespace", "payroll", False),
        ("off", "namespace", "-", False),
    ],
)
async def test_an_export_leaves_out_a_namespace_whose_label_the_caller_does_not_hold(
    caller: str, scope_type: str, scope_value: str, left_out: bool, exports, monkeypatch
) -> None:
    """The gate refuses a namespace whose default label the request does not hold, and an
    export leaves its rows out by name for such a caller: an org admin who does not read
    `hr`, which the label names. One who reads it, and every export with auth off, which
    reads every namespace, carries them."""
    from server.auth import authz, namespace_labels
    from server.core import grant_cache

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of([{"namespace": "payroll", "default_label": ["hr"]}])

    real = authz.claims_reach

    async def claims_reach(auth, org: str, namespace: str, *a):
        if namespace == "hr":
            return caller == "holder"
        return await real(auth, org, namespace, *a)

    hidden: list[tuple[str, ...]] = []

    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown, after=None):
        hidden.append(shown.hidden)
        rows = [{"namespace": STD, "value": "ok"}, {"namespace": "payroll", "value": "SECRET"}]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, None

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(h, "_export_memory", _mem)
    set_current_auth(None if caller == "off" else _admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type=scope_type, scope_value=scope_value, requester="ops@x"
        )
    )
    assert ("payroll" in hidden[0]) is left_out
    assert ("SECRET" in str(out.memory.rows)) is not left_out


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_list_export_shows_no_row_of_a_namespace_hidden_from_the_caller(
    exports, monkeypatch
) -> None:
    """Run on clickhouse-local, through the handler's own memory read: a namespace list is
    read as a user export is, so a restricted name the org admin holds no grant on and a
    collection it cannot read export no row, and a hidden set that could not be read
    refuses with a retryable 403 before any read."""
    import json
    from unittest.mock import AsyncMock

    from server.auth import sharing
    from server.core import pg

    named = [STD, PRIV, "col-team", "col-other"]
    reads: list[str] = []

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            reads.append(sql)
            values = ", ".join(
                f"('{ORG}', '{ns}', 'a', 'u1', '-', 'k', '\"v\"', 1)" for ns in named
            )
            insert = (
                "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id,"
                f" memory_key, value, version) VALUES {values}"
            )
            return run([ddl("memory"), insert], sql, params)

    monkeypatch.setattr(h, "_export_memory", _EXPORT_MEMORY)
    monkeypatch.setattr(store_exports, "_default_client", lambda: _Local())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-team"]))
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    export = ErasureExportInput(
        org=ORG, scope_type="namespace_list", scope_value=json.dumps(named), requester="ops@x"
    )
    out = await h.handle_erasure_export(export)
    assert sorted(r["namespace"] for r in out.memory.rows) == sorted([STD, "col-team"])
    assert out.counts["memory"] == 2 and len(reads) == 1

    async def _unread(org):
        return ["*"]

    monkeypatch.setattr(h.auth_context, "org_wide_read_hidden", _unread)
    with pytest.raises(AuthInsufficientError) as refused:
        await h.handle_erasure_export(export)
    assert refused.value.to_detail()["retryable"] is True
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_an_export_names_a_copys_source_only_to_a_reader_of_it(exports, monkeypatch) -> None:
    """An admin of the destination who does not read `vault` exports the ledger and audit
    rows of copies made from it. Fails when either section names `vault`, in a copy's
    arguments, a run's answer or an audit subject, when a copy's row keeps the digest of
    the arguments that named it, or when a source the caller reads, or the digest beside
    it, is blank."""
    import json

    def ledger(op, **args):
        return {"operation": op, "namespace": STD, "args": {**args, "_sha256": "0f" * 8}}

    copied = ledger("memory.copy_to", from_namespace="vault", memory_key="k")
    ran = ledger("memory.copy_rule.run", out_from_namespace="vault", rule_id="r")
    own = ledger("memory.copy_to", from_namespace=STD, memory_key="k")

    async def _events(org, scope_type, scope_value, *, limit, shown, after=None, as_of=None):
        return [copied, ran, own], None

    subject = {"from_namespace": "vault", "to_namespace": STD, "memory_key": "k"}

    async def _audit(org, scope_type, scope_value, *, limit, shown, after=None, **_k):
        rows = [{"event_type": "memory.copy_to", "subject": json.dumps(subject)}]
        return rows, None

    monkeypatch.setattr(h, "_export_agent_events", _events)
    monkeypatch.setattr(h, "_export_audit_log", _audit)
    set_current_auth(_admin(STD))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x")
    )
    # The digest of a call's arguments covers the source the call named, so it is blank
    # beside a blank `from_namespace`; a run's call names a rule and no source.
    assert [r["args"] for r in out.agent_events.rows] == [
        {"from_namespace": "", "memory_key": "k", "_sha256": ""},
        {"out_from_namespace": "", "rule_id": "r", "_sha256": "0f" * 8},
        {"from_namespace": STD, "memory_key": "k", "_sha256": "0f" * 8},
    ]
    [audited] = out.audit_log.rows
    assert json.loads(str(audited["subject"])) == {**subject, "from_namespace": ""}
    assert "vault" not in out.model_dump_json()


@pytest.mark.asyncio
async def test_a_user_export_matches_the_user_id_in_the_subject_the_caller_is_answered(
    exports, monkeypatch
) -> None:
    """A user's export matches the user id as a substring of an audit row's subject, and
    a copy's row names its source only to a reader of it. The user id here is part of the
    name of a restricted namespace the org admin holds no grant on. Fails when the row of
    a copy from that namespace is served to that caller or takes a place on the page, or
    when it is left out for a caller who reads the namespace."""
    import json

    def audited(n, event_type, subject):
        return {"namespace": STD, "event_type": event_type, "ts": datetime(2026, 2, 1),
                "request_id": f"a{n}", "subject": json.dumps(subject, sort_keys=True)}  # fmt: skip

    copy = {"from_namespace": PRIV, "to_namespace": STD, "memory_key": "k"}
    own = {"memory_key": "k", "user_id": "ops"}
    stored = [
        audited(0, "memory.copy_to", copy),
        audited(1, "memory.set", own),
        audited(2, "memory.set", own),
    ]

    async def _audit(org, needle, *, limit, shown, after, as_of):
        return [
            r
            for r in stored
            if needle in r["subject"]
            and (after is None or store_exports.AUDIT_KEY.of(r) > tuple(after))
        ][:limit]

    monkeypatch.setattr(h, "_export_audit_log", _EXPORT_AUDIT_LOG)
    monkeypatch.setattr(store_exports, "export_audit_by_subject_substring", _audit)
    request = ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value="ops", requester="ops@x", section_limit=2
    )
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(request)
    assert [r["request_id"] for r in out.audit_log.rows] == ["a1", "a2"]
    assert out.audit_log.next is None and PRIV not in out.model_dump_json()
    exports[(ORG, PRIV, "ops@x")] = Role.VIEWER
    set_current_auth(_admin(PRIV, role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(request)
    assert [r["request_id"] for r in out.audit_log.rows] == ["a0", "a1"]
    assert json.loads(str(out.audit_log.rows[0]["subject"])) == copy
    assert out.audit_log.next is not None


@pytest.mark.asyncio
async def test_an_export_serves_and_counts_only_the_audit_rows_its_label_scope_admits(
    exports, monkeypatch
) -> None:
    """An audit row that names a row of the derived shadow, which the caller's label scope
    does not read, is neither exported nor counted, and the row served carries no labels.
    Fails when the count is the rows read rather than those served."""
    import json

    from server.core import label_scope
    from server.core.label_scope import LabelScope

    label = {
        "namespace": f"{STD}~derived",
        "input_namespaces": ["r1#0"],
        "label_set_id": 7,
        "reach_removed": [],
    }
    subjects = [
        json.dumps({"memory_key": "plan", "row_labels": [label]}),
        json.dumps({"memory_key": "plain"}),
    ]

    async def _audit(org, scope_type, scope_value, *, limit, shown, **_page):
        rows = [{"event_type": "memory.set", "namespace": STD, "subject": s} for s in subjects]
        return rows, None

    async def _no_shadow(org, targets):
        return LabelScope(targets=(STD,))

    monkeypatch.setattr(h, "_export_audit_log", _audit)
    monkeypatch.setattr(label_scope, "_loader", _no_shadow)
    set_current_auth(_admin(STD))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x")
    )
    assert out.counts["audit_log"] == out.audit_log.count == 1
    assert [json.loads(str(r["subject"])) for r in out.audit_log.rows] == [{"memory_key": "plain"}]


@pytest.mark.asyncio
async def test_an_export_names_a_forks_original_only_to_a_reader_of_it(
    exports, monkeypatch
) -> None:
    """A fork's ledger row is filed under the fork's namespace and keeps the original's in
    `from_namespace`. Fails when an admin of the fork's namespace who does not read
    `vault` exports that name, or when the name of an original it reads is withheld."""

    def forked(original):
        args = {"from_namespace": original, "name": "deploy"}
        return {"operation": "skill.fork", "namespace": STD, "args": args}

    async def _events(org, scope_type, scope_value, *, limit, shown, after=None, as_of=None):
        return [forked("vault"), forked("handbook")], None

    monkeypatch.setattr(h, "_export_agent_events", _events)
    set_current_auth(_admin(STD, "handbook"))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x")
    )
    assert [r["args"] for r in out.agent_events.rows] == [
        {"from_namespace": "", "name": "deploy"},
        {"from_namespace": "handbook", "name": "deploy"},
    ]


@pytest.mark.asyncio
async def test_a_subject_export_needs_org_admin_like_the_erasure(exports) -> None:
    """erasure.request refuses a user_id erasure to a namespace ADMIN; exporting everything
    held about that user across the org is refused to the same caller."""
    from server.core.errors import AuthInsufficientError

    set_current_auth(_admin("*"))
    with pytest.raises(AuthInsufficientError):
        await h.handle_erasure_export(
            ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
        )


@pytest.mark.asyncio
async def test_an_export_of_dash_reads_its_audit_rows_as_an_org_wide_read_shows_them(
    exports, monkeypatch
) -> None:
    """An export of `-` reads the org's own audit rows, where the erasures that span
    namespaces file theirs: it leaves out what an org-wide read hides from the caller, the
    restricted namespaces the restricted gate does not admit it to and the collections it
    cannot read. A platform admin, which holds no role in the org, exports none of it.
    Another namespace's export is read as the namespace's own."""
    from unittest.mock import AsyncMock

    from server.auth import sharing

    read: list[Shown] = []

    async def _audit(org, scope_type, scope_value, *, limit, shown, after=None, **_k):
        read.append(shown)
        return [], None

    monkeypatch.setattr(h, "_export_audit_log", _audit)
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-team"]))
    platform = AuthInfo(
        subject="root", org=ORG, namespaces=("*",), roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )  # fmt: skip
    for auth, scope_value, shown in (
        (_admin("*", role=Role.ORG_ADMIN), "-", Shown(hidden=(PRIV,), collections=("col-team",))),
        (_admin("*"), "-", Shown(hidden=(PRIV,), collections=("col-team",))),
        (_admin("*", role=Role.ORG_ADMIN), STD, Shown()),
    ):
        set_current_auth(auth)
        await h.handle_erasure_export(
            ErasureExportInput(
                org=ORG, scope_type="namespace", scope_value=scope_value, requester="ops@x"
            )
        )
        assert read.pop() == shown, (auth.subject, auth.roles, scope_value)
    set_current_auth(platform)
    with pytest.raises(AuthInsufficientError):
        await h.handle_erasure_export(
            ErasureExportInput(org=ORG, scope_type="namespace", scope_value="-", requester="ops@x")
        )
    assert read == []


@pytest.mark.asyncio
async def test_auth_disabled_exports_everything(exports) -> None:
    set_current_auth(None)
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_the_export_audits_each_high_row_it_serves(exports, monkeypatch) -> None:
    def row(ns: str, key: str, sensitivity: str) -> dict:
        return {
            "namespace": ns,
            "memory_key": key,
            "memory_id": f"id-{key}",
            "version": 1,
            "sensitivity": sensitivity,
            "value": "v",
        }

    async def _mem(*_a, shown, **_k):
        rows = [row(STD, "plain", ""), row(STD, "vault", "high"), row(PRIV, "hidden", "high")]
        kept = [r for r in rows if _visible(shown, r["namespace"])]
        return kept, None

    audited: list[tuple[str, list[str]]] = []

    async def _emit_many(event, **kw):
        audited.append((kw["namespace"], [s["memory_key"] for s in kw["subjects"]]))

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    # An org admin with no grant on the restricted namespace: its rows are not served,
    # so they are not audited as read either.
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert [r["memory_key"] for r in out.memory.rows] == ["plain", "vault"]
    assert audited == [(STD, ["vault"])]


@pytest.mark.asyncio
async def test_an_export_audits_a_page_once_every_section_is_read(exports, monkeypatch) -> None:
    """A page's `memory.sensitive_read` rows are written once each of its sections is
    read: a page whose audit log, the last read of the page, cannot be read writes none.
    Fails when such a page writes one for its high memory or its high turn, or when the
    same page, served, does not write the memory's row and then the turn's."""

    class Unread(Exception):
        """The audit log could not be read."""

    async def _mem(*_a, shown, **_k):
        vault = {
            "namespace": STD,
            "memory_key": "vault",
            "memory_id": "id-vault",
            "version": 1,
            "sensitivity": "high",
            "value": "v",
        }
        return [vault], None

    async def _turns(*_a, **_k):
        # A turn whose text reads as high.
        return [_turn(STD, "m-turn", "my key is AKIA" + "ABCDEFGHIJKLMNOP")], False

    async def _unread(*_a, **_k):
        raise Unread

    audited: list[tuple[str, list[str]]] = []

    async def _emit_many(event, **kw):
        named = [s.get("memory_key") or s["msg_id"] for s in kw["subjects"]]
        audited.append((kw["namespace"], named))

    no_audit_log = h._export_audit_log  # the fixture's stand-in
    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h.erasure_exports, "export_conversations", _turns)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    monkeypatch.setattr(h, "_export_audit_log", _unread)
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    export = ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    with pytest.raises(Unread):
        await h.handle_erasure_export(export)
    assert audited == []
    monkeypatch.setattr(h, "_export_audit_log", no_audit_log)
    out = await h.handle_erasure_export(export)
    assert [r["memory_key"] for r in out.memory.rows] == ["vault"]
    assert [r["msg_id"] for r in out.conversations.rows] == ["m-turn"]
    assert audited == [(STD, ["vault"]), (STD, ["m-turn"])]


@pytest.mark.asyncio
async def test_the_audit_row_of_a_high_row_carrying_a_removal_takes_its_label(
    exports, monkeypatch
) -> None:
    """The export reads each memory row with its label columns: the `memory.sensitive_read`
    subject of a high row that carries a removal holds its label, so a reader the removal
    leaves out is not listed it, that of a plain high row holds none, and no served row
    carries the columns."""
    removal = "finance#0:default_label"

    def row(key: str, reach_removed: list[str]) -> dict:
        return {
            "namespace": STD,
            "memory_key": key,
            "memory_id": f"id-{key}",
            "version": 1,
            "sensitivity": "high",
            "value": "v",
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": reach_removed,
        }

    async def _mem(*_a, shown, **_k):
        return [row("plain", []), row("removed", [removal])], None

    audited: list[dict] = []

    async def _emit_many(event, **kw):
        audited.extend(kw["subjects"])

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    set_current_auth(_admin(STD))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x")
    )
    label = {
        "namespace": STD,
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [removal],
    }
    assert audited == [
        {"memory_key": "plain", "memory_id": "id-plain", "version": 1, "row_labels": []},
        {"memory_key": "removed", "memory_id": "id-removed", "version": 1, "row_labels": [label]},
    ]
    assert all("reach_removed" not in r and "label_set_id" not in r for r in out.memory.rows)
    assert all("input_namespaces" not in r for r in out.memory.rows)


@pytest.mark.asyncio
async def test_a_user_export_carries_their_personal_collection_and_no_other_unread_one(
    exports, monkeypatch
) -> None:
    from server.core.principals import personal_name

    mine, theirs = personal_name(ORG, "user:u1"), personal_name(ORG, "user:u2")

    async def _mem(org, scope_type, scope_value, *, include_tombstoned, limit, shown, after=None):
        rows = [{"namespace": ns, "value": ns} for ns in (STD, mine, theirs, "col-hr")]
        kept = [r for r in rows if _visible(shown, r["namespace"])][:limit]
        return kept, None

    async def _readable(auth, org):
        return []

    monkeypatch.setattr(h, "_export_memory", _mem)
    monkeypatch.setattr(h.sharing, "readable", _readable)
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    assert [r["namespace"] for r in out.memory.rows] == [STD, mine]
    assert out.counts["memory"] == 2


@pytest.mark.asyncio
async def test_a_user_export_carries_their_conversation_rows_and_audits_the_high_ones(
    exports, monkeypatch
) -> None:
    """A user's turns and saved messages are exported, a row of a restricted namespace
    the caller may not read is not, and each one whose text reads as high is
    labelled 'high' and audited as served."""
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    seen_as_of: list[datetime] = []

    async def _conversations(
        org, scope_type, scope_value, *, include_tombstoned, limit, max_bytes, as_of, shown, after
    ):
        assert scope_type == "user_id" and scope_value == "u1" and include_tombstoned
        assert max_bytes == h.settings.erasure_export_conversation_max_bytes
        seen_as_of.append(as_of)
        stored = [
            _turn(STD, "m-saved", "the renewal clause", saved=True),
            _turn(STD, "m-turn", f"my key is {key}"),
            # A saved turn whose content is plain and whose reasoning holds a key.
            _turn(STD, "m-reasoned", "plain", saved=True, reasoning=f"use {key}"),
            _turn(PRIV, "m-hidden", "restricted", saved=True),
        ]
        return [r for r in stored if _visible(shown, r["namespace"])][:limit], False

    async def _threads(
        org, scope_type, scope_value, *, include_tombstoned, limit, shown, after=None
    ):
        thread = {"namespace": STD, "agent": "bot", "metadata": "{}"}
        return [
            {**thread, "thread_id": "t1", "title": "Renewal"},
            {**thread, "thread_id": "t2", "title": f"key {key}"},
        ]

    audited: list[tuple[str, list[dict]]] = []

    async def _emit_many(event, **kw):
        audited.append((kw["namespace"], kw["subjects"]))

    monkeypatch.setattr(h.erasure_exports, "export_conversations", _conversations)
    monkeypatch.setattr(h.erasure_exports, "export_conversation_threads", _threads)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))
    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops@x")
    )
    # Turns are read as of the moment the archive is stamped with.
    assert seen_as_of == [out.exported_at]
    rows = out.conversations.rows
    assert [(r["msg_id"], r["is_saved"], r["sensitivity"]) for r in rows] == [
        ("m-saved", True, ""),
        ("m-turn", False, "high"),
        ("m-reasoned", True, "high"),
    ]
    assert out.counts["conversations"] == 3 and not out.conversations.truncated
    threads = out.conversation_threads.rows
    assert [(t["thread_id"], t["sensitivity"]) for t in threads] == [("t1", ""), ("t2", "high")]
    assert out.counts["conversation_threads"] == 2
    assert audited == [
        (
            STD,
            [
                {"agent": "bot", "thread_id": "t1", "msg_id": "m-turn"},
                {"agent": "bot", "thread_id": "t1", "msg_id": "m-reasoned"},
            ],
        ),
        (STD, [{"agent": "bot", "thread_id": "t2"}]),
    ]


@pytest.mark.asyncio
async def test_a_namespace_export_marks_conversations_truncated_past_the_byte_budget(
    exports, monkeypatch
) -> None:
    """A namespace export reads the namespace's turns; when the read stopped at the byte
    budget the section says so, though it holds fewer rows than `section_limit`."""

    async def _conversations(
        org, scope_type, scope_value, *, include_tombstoned, limit, max_bytes, as_of, shown, after
    ):
        assert (scope_type, scope_value, limit) == ("namespace", STD, 10)
        return [_turn(STD, "m-1", "first")], True

    monkeypatch.setattr(h.erasure_exports, "export_conversations", _conversations)
    set_current_auth(_admin(STD))
    out = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type="namespace", scope_value=STD, requester="ops@x", section_limit=10
        )
    )
    assert [r["msg_id"] for r in out.conversations.rows] == ["m-1"]
    assert out.counts["conversations"] == 1 and out.conversations.truncated
    assert out.conversations.next is not None and out.conversations.next.arguments["cursor"]


@pytest.mark.asyncio
async def test_the_exported_audit_row_names_the_token_not_the_body(exports, monkeypatch) -> None:
    emitted: list[dict] = []

    async def _emit(**kw):
        emitted.append(kw)
        return "h"

    monkeypatch.setattr(h.audit, "emit", _emit)
    set_current_auth(_admin(STD))
    await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="namespace", scope_value=STD, requester="dpo@y")
    )
    (row,) = [e for e in emitted if e["event_type"] == "erasure.exported"]
    assert row["actor"] == "human:ops@x"
    assert row["subject"]["requester"] == "dpo@y"


def _turn(ns: str, msg_id: str, content: str, *, saved: bool = False, reasoning: str = "") -> dict:
    return {
        "namespace": ns,
        "agent": "bot",
        "thread_id": "t1",
        "ts": datetime(2026, 1, 2, 3, 4, 5),
        "msg_id": msg_id,
        "content": content,
        "reasoning": reasoning,
        "metadata": "{}",
        "is_saved": saved,
    }


def _visible(shown, namespace: str) -> bool:
    """What `Shown.clause()` keeps, for the fakes above."""
    if namespace in shown.hidden:
        return False
    return (
        shown.collections is None
        or not namespace.startswith("col-")
        or (namespace in shown.collections)
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("shown", "first"),
    [
        (Shown(hidden=(PRIV,), collections=("col-me-1",)), "col-me-1"),
        (Shown(), "col-a-hidden"),  # a platform admin: nothing left out
    ],
)
def test_an_export_leaves_out_what_it_may_not_show_before_its_limit(shown, first) -> None:
    """Run on clickhouse-local: a hidden collection's chunk sorts first, and the
    page of one still holds the visible chunk after it."""

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            names = ", ".join(f"'{ns}'" for ns in ("col-a-hidden", "col-me-1", PRIV, STD))
            insert = (
                "INSERT INTO loom.chunks (org, namespace, user_id, source_uri, chunk_idx,"
                f" content, context, embedding) SELECT '{ORG}', ns, 'u1', 'doc', 0, 'text', 'Doc',"
                f" arrayWithConstant(3072, toBFloat16(0)) FROM (SELECT arrayJoin([{names}]) AS ns)"
            )
            # The table's vector column uses the codec the migration enables.
            setup = ["SET enable_quantized_codec = 1", ddl("chunks"), insert]
            return run(setup, sql, params)

    got = asyncio.run(
        store_exports.export_knowledge(ORG, "user_id", "u1", limit=1, shown=shown, ch=_Local())
    )
    assert [r["namespace"] for r in got] == [first]
    assert got[0]["context"] == "Doc"  # the chunk's stored context is exported with it


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_export_leaves_out_more_hidden_namespaces_than_one_parameter_carries(tmp_path) -> None:
    """1,100 hidden names, longer together than one parameter may be: the clause binds
    them in parameters that each fit and together hold every name once, and a read, by a
    client that refuses a longer parameter, holds the readable namespace's row and
    neither the first hidden name's nor the last's. Fails when the list is bound whole,
    and when a name in a later parameter is exported."""
    many = tuple(f"r{i:063d}" for i in range(1100))
    shown = Shown(hidden=many)
    sql, params = shown.clause()
    bound = [part for name, part in params.items() if name.startswith("shown_hidden")]
    assert not fits(many) and len(bound) == 2 and all(fits(part) for part in bound)
    assert [name for part in bound for name in part] == list(many)

    values = ", ".join(
        f"(now64(3), '{ORG}', '{ns}', 'memory.set', 'user u1')" for ns in (many[0], STD, many[-1])
    )
    ch = FieldBoundCH(
        tmp_path,
        ddl("audit_log"),
        f"INSERT INTO loom.audit_log (ts, org, namespace, event_type, subject) VALUES {values}",
    )
    got = asyncio.run(
        store_exports.export_audit_by_subject_substring(ORG, "u1", limit=10, shown=shown, ch=ch)
    )
    assert [r["namespace"] for r in got] == [STD]
    assert ch.statements == 1


_TURNS = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id,"
    " role, content, user_id, ts, is_saved, saved_at, tombstoned_at) VALUES"
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-saved', 'user', 'aaaa', 'u1',"
    " '2026-01-01 00:00:01', true, '2026-01-02 00:00:00', NULL),"
    # A sub-second stamp, as a real turn has: the text read must still reach it.
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-turn', 'assistant', 'bbbb', 'u1',"
    " '2026-01-01 00:00:02.500', false, NULL, NULL),"
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-gone', 'user', 'cccc', 'u1',"
    " '2026-01-01 00:00:03', false, NULL, '2026-01-03 00:00:00'),"
    f" ('{ORG}', '{STD}', 'bot', 't2', 'm-other', 'user', 'dddd', 'u2',"
    " '2026-01-01 00:00:01', true, '2026-01-02 00:00:00', NULL),"
    f" ('{ORG}', 'col-hidden', 'bot', 't3', 'm-col', 'user', 'eeee', 'u1',"
    " '2026-01-01 00:00:01', true, '2026-01-02 00:00:00', NULL),"
    # Appended after the export started (`_AS_OF`): never read.
    f" ('{ORG}', '{STD}', 'bot', 't1', 'm-later', 'user', 'ffff', 'u1',"
    " '2026-03-01 00:00:00', false, NULL, NULL)"
)
_AS_OF = datetime(2026, 2, 1)
# An org admin who may read no collection.
_NO_COLLECTIONS = Shown(collections=())
# What an org admin with no grant on PRIV and no readable collection is shown.
_HIDING = Shown(hidden=(PRIV,), collections=())


class _LocalTurns:
    """clickhouse-local holding `_TURNS`: six bytes of text a row (content, '{}' metadata).
    Each `ts` comes back as a datetime, as the server's client returns it."""

    async def query_all(self, sql, params=None, **_k):
        rows = run([ddl("conversations"), _TURNS], sql, params)
        return [{**r, "ts": datetime.fromisoformat(r["ts"])} if "ts" in r else r for r in rows]


def _read_turns(
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned=True,
    max_bytes=1000,
    shown=_NO_COLLECTIONS,
):
    return asyncio.run(
        store_exports.export_conversations(
            ORG,
            scope_type,
            scope_value,
            include_tombstoned=include_tombstoned,
            limit=10,
            max_bytes=max_bytes,
            as_of=_AS_OF,
            shown=shown,
            ch=_LocalTurns(),
        )
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "include_tombstoned", "expected"),
    [
        ("user_id", "u1", True, ["m-saved", "m-turn", "m-gone"]),
        ("user_id", "u1", False, ["m-saved", "m-turn"]),
        ("namespace", STD, True, ["m-saved", "m-turn", "m-gone", "m-other"]),
        ("namespace", STD, False, ["m-saved", "m-turn", "m-other"]),
    ],
)
def test_an_export_reads_the_turns_and_saved_messages_in_scope(
    scope_type, scope_value, include_tombstoned, expected
) -> None:
    """Run on clickhouse-local: the turns and saved messages of the user or namespace, in
    thread order, without another scope's rows or a collection the caller may not read."""
    got, over_budget = _read_turns(scope_type, scope_value, include_tombstoned=include_tombstoned)
    assert [r["msg_id"] for r in got] == expected and not over_budget
    assert "m-later" not in {r["msg_id"] for r in got}  # stamped after `as_of`
    assert "row_bytes" not in got[0] and "bytes_before" not in got[0]
    assert got[0]["is_saved"] is True and got[0]["saved_at"] is not None


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_user_export_reads_the_saved_messages_in_their_own_collection() -> None:
    """Run on clickhouse-local: a saved-only message in the user's personal collection
    (`@me`) is exported once that collection is among those shown, as the handler adds it
    for a user export."""
    got, _ = _read_turns(
        "user_id", "u1", include_tombstoned=False, shown=Shown(collections=("col-hidden",))
    )
    assert [r["msg_id"] for r in got] == ["m-col", "m-saved", "m-turn"]
    assert got[0]["namespace"] == "col-hidden" and got[0]["is_saved"] is True


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("max_bytes", "expected", "over_budget"),
    [
        (1, ["m-saved"], True),  # the first turn is read whatever its size
        (6, ["m-saved"], True),
        (7, ["m-saved", "m-turn"], True),
        (13, ["m-saved", "m-turn", "m-gone"], False),
    ],
)
def test_the_turns_stop_at_the_byte_budget_and_say_so(max_bytes, expected, over_budget) -> None:
    """Run on clickhouse-local: a turn is read while the text before it is under the budget,
    and rows left past it are reported."""
    got, cut = _read_turns("user_id", "u1", max_bytes=max_bytes)
    assert [r["msg_id"] for r in got] == expected
    assert cut is over_budget


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "include_tombstoned", "shown", "expected"),
    [
        ("user_id", "u1", True, _HIDING, [(STD, "t1", "Renewal"), (STD, "t4", "gone")]),
        ("user_id", "u1", False, _HIDING, [(STD, "t1", "Renewal")]),
        (
            "namespace",
            STD,
            False,
            _HIDING,
            [(STD, "t1", "Renewal"), (STD, "t2", "theirs"), (STD, "t3", "moved")],
        ),
        # Shown everything (a platform admin): the restricted and collection threads too.
        (
            "user_id",
            "u1",
            False,
            Shown(),
            [
                ("col-hidden", "t6", "collection"),
                (STD, "t1", "Renewal"),
                (PRIV, "t5", "restricted"),
            ],
        ),
    ],
)
def test_an_export_reads_the_latest_version_of_the_threads_in_scope(
    scope_type, scope_value, include_tombstoned, shown, expected
) -> None:
    """Run on clickhouse-local: one row per thread, its latest version, filtered after the
    latest is chosen (t3 moved from u1 to u2, so u1's export leaves it out), without the
    threads of a restricted namespace or a collection the caller may not read."""

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            insert = (
                "INSERT INTO loom.conversation_threads (org, namespace, agent, thread_id,"
                " title, user_id, created_at, updated_at, tombstoned_at) VALUES"
                f" ('{ORG}', '{STD}', 'bot', 't1', 'old', 'u1', '2026-01-01', '2026-01-01', NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't1', 'Renewal', 'u1', '2026-01-01', '2026-01-02',"
                " NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't2', 'theirs', 'u2', '2026-01-01', '2026-01-01',"
                " NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't3', 'mine', 'u1', '2026-01-01', '2026-01-01', NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't3', 'moved', 'u2', '2026-01-01', '2026-01-02', NULL),"
                f" ('{ORG}', '{STD}', 'bot', 't4', 'gone', 'u1', '2026-01-01', '2026-01-01',"
                " '2026-01-03'),"
                f" ('{ORG}', '{PRIV}', 'bot', 't5', 'restricted', 'u1', '2026-01-01',"
                " '2026-01-01', NULL),"
                f" ('{ORG}', 'col-hidden', 'bot', 't6', 'collection', 'u1', '2026-01-01',"
                " '2026-01-01', NULL)"
            )
            return run([ddl("conversation_threads"), insert], sql, params)

    got = asyncio.run(
        store_exports.export_conversation_threads(
            ORG,
            scope_type,
            scope_value,
            include_tombstoned=include_tombstoned,
            limit=10,
            shown=shown,
            ch=_Local(),
        )
    )
    assert [(r["namespace"], r["thread_id"], r["title"]) for r in got] == expected


def test_a_turn_written_between_the_size_pass_and_the_text_read_is_not_served() -> None:
    """A turn the size pass never measured is dropped, and the measured turn it pushed
    out of the text read's page marks the section truncated."""

    def key(thread: str, second: int, msg: str) -> dict:
        ts = datetime(2026, 1, 1, 0, 0, second)
        return {"namespace": STD, "thread_id": thread, "ts": ts, "msg_id": msg, "row_bytes": 6}

    class _Racing:
        async def query_all(self, sql, params=None, **_k):
            if "rows_read" in sql:
                return [
                    {**key("t1", 1, "m1"), "rows_read": 2},
                    {**key("t9", 1, "m9"), "rows_read": 2},
                ]
            # A turn appended to t1 meanwhile sorts before t9's and takes its place.
            assert params["kept"] == 2
            return [
                {**key("t1", 1, "m1"), "content": "a"},
                {**key("t1", 2, "m-new"), "content": "huge"},
            ]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Racing(),
        )
    )
    assert [r["msg_id"] for r in got] == ["m1"] and left_out


def test_two_measured_copies_of_one_turn_are_both_served() -> None:
    """A save racing a transcript append can leave two rows of one turn; both were
    measured, so both are served and nothing is reported left out."""
    turn = {
        "namespace": STD,
        "thread_id": "t1",
        "ts": datetime(2026, 1, 1),
        "msg_id": "m1",
        "row_bytes": 6,
    }

    class _Twice:
        async def query_all(self, sql, params=None, **_k):
            if "rows_read" in sql:
                return [{**turn, "rows_read": 2}, {**turn, "rows_read": 2}]
            assert params["kept"] == 2
            return [{**turn, "is_saved": True}, {**turn, "is_saved": False}]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Twice(),
        )
    )
    assert [r["is_saved"] for r in got] == [True, False] and not left_out
    assert all("row_bytes" not in r for r in got)


def test_the_turns_stop_at_the_row_limit_without_reading_the_next_ones_text() -> None:
    """The size pass reads one row past `limit` to say more exist; the text read asks
    only for the `limit` rows served."""

    def turn(msg: str) -> dict:
        return {
            "namespace": STD,
            "thread_id": "t1",
            "ts": datetime(2026, 1, 1),
            "msg_id": msg,
            "row_bytes": 6,
        }

    class _Full:
        async def query_all(self, sql, params=None, **_k):
            if "rows_read" in sql:
                assert params["lim"] == 3 and "WITH TIES" in sql
                return [{**turn(m), "rows_read": 3} for m in ("m1", "m2", "m3")]
            assert params["kept"] == 2 and params["last_mid"] == "m2"
            return [turn("m1"), turn("m2")]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=2,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Full(),
        )
    )
    assert [r["msg_id"] for r in got] == ["m1", "m2"] and left_out


def test_an_uncounted_copy_that_ties_on_the_last_key_is_not_served() -> None:
    """Two copies of one turn share its sort key; when the text read returns a copy the
    size pass never measured (written meanwhile), it is dropped by its size and the
    section says rows are missing."""
    key = {"namespace": STD, "thread_id": "t1", "ts": datetime(2026, 1, 1), "msg_id": "m1"}

    class _Tie:
        async def query_all(self, sql, params=None, **_k):
            if "rows_read" in sql:
                return [{**key, "row_bytes": 6, "rows_read": 1}]
            return [{**key, "row_bytes": 999, "content": "huge"}]

    got, left_out = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=6,
            as_of=_AS_OF,
            ch=_Tie(),
        )
    )
    assert got == [] and left_out


def test_a_page_keeps_a_turns_copies_together() -> None:
    """The copies of one turn tie on the key the next page reads past: a page that cannot
    hold them all ends before them, and one turn with more copies than a page is served
    whole."""

    def copy(msg: str, n: int) -> dict:
        ts = datetime(2026, 1, 1)
        row = {"namespace": STD, "thread_id": "t1", "ts": ts, "msg_id": msg, "row_bytes": n}
        return {**row, "rows_read": 3}

    class _Copies:
        def __init__(self, sizes: list[dict]) -> None:
            self.sizes = sizes
            self.kept = 0

        async def query_all(self, sql, params=None, **_k):
            if "rows_read" in sql:
                return self.sizes
            self.kept = params["kept"]
            return [{k: v for k, v in r.items() if k != "rows_read"} for r in self.sizes]

    def read(sizes: list[dict], limit: int) -> tuple[list[str], bool, int]:
        ch = _Copies(sizes)
        got, more = asyncio.run(
            store_exports.export_conversations(
                ORG,
                "namespace",
                STD,
                include_tombstoned=True,
                limit=limit,
                max_bytes=100,
                as_of=_AS_OF,
                ch=ch,
            )
        )
        return [r["msg_id"] for r in got], more, ch.kept

    # m1's two copies do not fit beside m0: the page ends before them.
    assert read([copy("m0", 6), copy("m1", 6), copy("m1", 7)], 2) == (["m0"], True, 1)
    # Three copies of m1 on a page of two: all three, and another page may follow.
    assert read([copy("m1", 6), copy("m1", 7), copy("m1", 8)], 2) == (["m1"] * 3, True, 3)


def test_a_copy_pushed_out_of_the_text_read_leaves_its_turn_to_the_next_page() -> None:
    """A tombstone of an earlier turn of the page, written between the two statements,
    pushes the last copy of the page's last turn out of the text read: the page ends
    before that turn, so the next page, read past the last turn served, holds both its
    copies and none is lost."""

    def copy(msg: str, n: int) -> dict:
        ts = datetime(2026, 1, 1)
        return {"namespace": STD, "thread_id": "t1", "ts": ts, "msg_id": msg, "row_bytes": n}

    class _Pushed:
        async def query_all(self, sql, params=None, **_k):
            if "rows_read" in sql:
                return [
                    {**r, "rows_read": 3} for r in (copy("m0", 6), copy("m1", 6), copy("m1", 7))
                ]
            assert params["kept"] == 3
            # m0's tombstone, written meanwhile, takes the place of m1's second copy.
            return [copy("m0", 6), {**copy("m0", 6), "tombstone": True}, copy("m1", 6)]

    got, more = asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace",
            STD,
            include_tombstoned=True,
            limit=10,
            max_bytes=100,
            as_of=_AS_OF,
            ch=_Pushed(),
        )
    )
    assert [r["msg_id"] for r in got] == ["m0"] and "tombstone" not in got[0] and more


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("limit", "max_bytes"), [(1, 1000), (2, 1000), (10, 1)])
def test_a_walk_serves_each_copy_of_a_turn_once(limit: int, max_bytes: int) -> None:
    """Run on clickhouse-local: a turn written twice (a tombstone beside the row) is read
    with both copies on one page, whatever the page's rows or bytes, and the walk past
    each page's last key serves every row once."""
    copies = [
        _TURNS,
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " content, user_id, ts, is_saved, saved_at, tombstoned_at) VALUES"
        f" ('{ORG}', '{STD}', 'bot', 't1', 'm-turn', 'user', 'bbbb', 'u1',"
        " '2026-01-01 00:00:02.500', false, NULL, '2026-01-04 00:00:00')",
    ]

    class _Local:
        async def query_all(self, sql, params=None, **_k):
            rows = run([ddl("conversations"), *copies], sql, params)
            return [{**r, "ts": datetime.fromisoformat(r["ts"])} if "ts" in r else r for r in rows]

    served: list[tuple[str, bool]] = []
    after = None
    for _ in range(10):
        got, more = asyncio.run(
            store_exports.export_conversations(
                ORG,
                "user_id",
                "u1",
                include_tombstoned=True,
                limit=limit,
                max_bytes=max_bytes,
                as_of=_AS_OF,
                shown=_NO_COLLECTIONS,
                after=after,
                ch=_Local(),
            )
        )
        served += [(r["msg_id"], r["tombstoned_at"] is not None) for r in got]
        if not more:
            break
        after = store_exports.CONVERSATION_KEY.of(got[-1])
    assert sorted(served) == [
        ("m-gone", True),
        ("m-saved", False),
        ("m-turn", False),
        ("m-turn", True),
    ]


def test_under_postgres_the_memory_section_reads_the_authoritys_heads(monkeypatch) -> None:
    """Under the Postgres authority the memory section is the heads Postgres holds (a
    committed write ClickHouse has not received is in, a delete it has not received is
    out), filtered by the same scope and visibility before the LIMIT; ClickHouse is not
    read."""
    from server.core import pg

    seen: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        seen.append((sql, args))
        return [
            {
                "org": ORG,
                "namespace": STD,
                "agent": "a",
                "user_id": "u",
                "session_id": "-",
                "memory_id": "00000000-0000-0000-0000-000000000001",
                "memory_key": "k",
                "version": 7,
                "content_key": CONTENT_KEY,
                "row": sealed(
                    {
                        "memory_type": "semantic",
                        "value": '"v"',
                        "confidence": 0.5,
                        "source_trace": "t",
                        "sensitivity": "low",
                        "created_at": "2026-01-02T03:04:05",
                        "expires_at": None,
                        "tombstoned_at": None,
                    }
                ),
            }
        ]

    async def _no_clickhouse(*_a, **_k):
        raise AssertionError("ClickHouse read under the Postgres authority")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    monkeypatch.setattr(store_exports, "export_memory", _no_clickhouse)
    shown = Shown(hidden=(PRIV,), collections=("col-a",))
    kept, after = asyncio.run(
        h._export_memory(ORG, "user_id", "u", include_tombstoned=False, limit=1, shown=shown)
    )
    assert len(kept) == 1 and after is None
    assert kept[0]["value"] == '"v"' and kept[0]["version"] == 7
    assert kept[0]["created_at"] == datetime(2026, 1, 2, 3, 4, 5)
    assert kept[0]["tombstoned_at"] is None
    [(sql, args)] = seen
    assert "FROM loom.memory_current" in sql and "user_id = $2" in sql
    assert "row->>'tombstoned_at' IS NULL" in sql
    # No mirror, code store, derived shadow or the org layer is exported.
    assert "namespace !~ '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$'" in sql
    assert args == (ORG, "u", 2, [PRIV], "col-", ["col-a"])


def test_under_postgres_a_list_exports_the_conversations_and_thread_heads_of_each_name(
    monkeypatch,
) -> None:
    """Under the Postgres authority a namespace list bounds the turns' tombstone and saved
    state joins by its names, as a namespace bounds them, and the thread heads bind the
    names as one array, less a name Postgres cannot store."""
    import json

    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    scope = json.dumps([STD, PRIV, "bad\x00"])
    sent: list[tuple[str, dict]] = []

    class _Recording:
        async def query_all(self, sql, params=None, **_k):
            sent.append((sql, dict(params or {})))
            return []

    asyncio.run(
        store_exports.export_conversations(
            ORG,
            "namespace_list",
            scope,
            include_tombstoned=False,
            limit=10,
            max_bytes=1000,
            as_of=_AS_OF,
            ch=_Recording(),
        )
    )
    [(sql, params)] = sent
    bound = "org = {org:String} AND namespace IN {scope_names:Array(String)}"
    assert f"FROM loom.conversation_states WHERE {bound}" in " ".join(sql.split())
    # the tombstone join, the saved state join and the turns
    assert sql.count("namespace IN {scope_names:Array(String)}") == 3
    assert params["scope_names"] == [STD, PRIV, "bad\x00"]

    fetched: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        fetched.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", _fetch)
    asyncio.run(
        store_exports.export_conversation_thread_heads(
            ORG, "namespace_list", scope, include_tombstoned=False, limit=10
        )
    )
    [(sql, args)] = fetched
    assert "FROM loom.conversation_threads" in sql and "namespace = ANY($2::text[])" in sql
    assert args[:3] == (ORG, [STD, PRIV], 10)


def test_under_postgres_a_scope_postgres_cannot_store_exports_no_memory(monkeypatch) -> None:
    from server.core import pg

    async def _fetch(*_a):
        raise AssertionError("sent to Postgres")

    monkeypatch.setattr(pg, "fetch", _fetch)
    for scope in ("u\x00", "u\ud800"):
        rows = asyncio.run(
            store_exports.export_memory_heads(
                ORG, "user_id", scope, include_tombstoned=True, limit=5
            )
        )
        assert rows == []


@pytest.mark.asyncio
async def test_a_user_export_carries_their_typed_records_and_decisions_and_audits_the_high_ones(
    exports, monkeypatch
) -> None:
    """A user's typed records (`loom.memory_records`) — custom schemas and decisions with
    `owner`, `category`, `decision_maker`, `due` — are exported with their field values;
    unreadable restricted namespaces are left out, the user's personal collection is kept,
    high-sensitivity records (including JSON-escaped values) are labelled 'high' and
    audited with their row labels, and label columns are stripped from every served row."""
    import json

    from server.core.principals import personal_name

    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEF\n-----END PRIVATE KEY-----"
    removal = "finance#0:default_label"
    mine = personal_name(ORG, "user:u-42")

    def rec(
        ns: str,
        schema: str,
        memory_key: str,
        rid: str,
        payload: dict,
        *,
        reach_removed: list[str] | None = None,
    ) -> dict:
        return {
            "org": ORG,
            "namespace": ns,
            "schema_id": "00000000-0000-0000-0000-000000000010",
            "schema_name": schema,
            "memory_key": memory_key,
            "memory_id": None,
            "record_id": rid,
            "identity_agent": "desk",
            "user_id": "u-42",
            "session_id": "-",
            "record_json": json.dumps(payload, sort_keys=True),
            "status": "active",
            "valid_at": None,
            "valid_to": None,
            "version": 1,
            "created_at": datetime(2026, 2, 1),
            "updated_at": datetime(2026, 2, 1),
            "tombstoned_at": None,
            "source_class": "asserted",
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": list(reach_removed or []),
        }

    stored = [
        rec(
            STD,
            "contact",
            "contact:u-42",
            "00000000-0000-0000-0000-000000000001",
            {"home_address": "12 Elm Street", "phone": "+1 555 0100"},
        ),
        rec(
            STD,
            "decision",
            "decision:billing:refund",
            "00000000-0000-0000-0000-000000000002",
            {
                "category": "billing",
                "scenario": "Refund for a late order",
                "outcome": "Refund in full",
                "reasoning": "The carrier lost it",
                "owner": "Ana Ruiz",
                "decision_maker": "Sam Lee",
                "due": "2026-03-01",
            },
        ),
        rec(
            STD,
            "credential",
            "cred:aws",
            "00000000-0000-0000-0000-000000000003",
            {"token": f"use {key}"},
            reach_removed=[removal],
        ),
        rec(
            mine,
            "credential",
            "cred:pem",
            "00000000-0000-0000-0000-000000000004",
            {"private_key": pem},
        ),
        rec(
            PRIV,
            "contact",
            "contact:hidden",
            "00000000-0000-0000-0000-000000000005",
            {"home_address": "99 Secret Ln"},
        ),
    ]

    async def _records(
        org, scope_type, scope_value, *, include_tombstoned, limit, shown, after=None, ch=None
    ):
        assert scope_type == "user_id" and scope_value == "u-42" and include_tombstoned
        return [r for r in stored if _visible(shown, r["namespace"])][:limit]

    audited: list[tuple[str, list[dict]]] = []

    async def _emit_many(event, **kw):
        assert event == "memory.sensitive_read"
        audited.append((kw["namespace"], kw["subjects"]))

    async def _readable(auth, org):
        return []

    monkeypatch.setattr(h.pg, "enabled", lambda: False)
    monkeypatch.setattr(h.erasure_exports, "export_memory_records", _records)
    monkeypatch.setattr(h, "_export_memory_records", _EXPORT_MEMORY_RECORDS)
    monkeypatch.setattr(h.sharing, "readable", _readable)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    set_current_auth(_admin("*", role=Role.ORG_ADMIN))

    out = await h.handle_erasure_export(
        ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u-42", requester="dpo@x.com")
    )
    assert out.memory_records is not None
    rows = out.memory_records.rows
    assert out.counts["memory_records"] == 4
    dumped = out.model_dump_json()
    for expected in (
        "12 Elm Street",
        "+1 555 0100",
        "Ana Ruiz",
        "billing",
        "Sam Lee",
        "2026-03-01",
    ):
        assert expected in dumped
    assert "99 Secret Ln" not in dumped
    assert [(r["schema_name"], r["memory_key"], r["sensitivity"]) for r in rows] == [
        ("contact", "contact:u-42", ""),
        ("decision", "decision:billing:refund", ""),
        ("credential", "cred:aws", "high"),
        ("credential", "cred:pem", "high"),
    ]
    assert all(
        "input_namespaces" not in r and "label_set_id" not in r and "reach_removed" not in r
        for r in rows
    )
    expected_label = {
        "namespace": STD,
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [removal],
    }
    assert audited == [
        (
            STD,
            [
                {
                    "record_id": "00000000-0000-0000-0000-000000000003",
                    "schema_name": "credential",
                    "memory_key": "cred:aws",
                    "version": 1,
                    "row_labels": [expected_label],
                }
            ],
        ),
        (
            mine,
            [
                {
                    "record_id": "00000000-0000-0000-0000-000000000004",
                    "schema_name": "credential",
                    "memory_key": "cred:pem",
                    "version": 1,
                    "row_labels": [],
                }
            ],
        ),
    ]


@pytest.mark.asyncio
async def test_export_memory_records_filters_tombstoned_and_uses_skip_index_settings() -> None:
    """`export_memory_records` queries `loom.memory_records FINAL` with `FINAL_SKIPS_RESERVED`,
    applies `Shown` before `LIMIT`, excludes tombstoned rows when `include_tombstoned=False`,
    and stringifies UUID columns."""
    from uuid import UUID

    from server.core.naming import FINAL_SKIPS_RESERVED

    sent: list[tuple[str, dict, dict | None]] = []

    class _CH:
        async def query_all(self, sql, params=None, settings=None, **_k):
            sent.append((sql, dict(params or {}), settings))
            return [
                {
                    "org": ORG,
                    "namespace": STD,
                    "schema_id": UUID("00000000-0000-0000-0000-000000000010"),
                    "schema_name": "contact",
                    "memory_key": "k1",
                    "memory_id": UUID("00000000-0000-0000-0000-000000000020"),
                    "record_id": UUID("00000000-0000-0000-0000-000000000030"),
                    "identity_agent": "desk",
                    "user_id": "u-42",
                    "session_id": "-",
                    "record_json": '{"phone":"+1 555 0100"}',
                    "status": "active",
                    "valid_at": None,
                    "valid_to": None,
                    "version": 1,
                    "created_at": datetime(2026, 2, 1),
                    "updated_at": datetime(2026, 2, 1),
                    "tombstoned_at": None,
                    "source_class": "asserted",
                    "input_namespaces": [],
                    "label_set_id": 0,
                    "reach_removed": [],
                }
            ]

    shown = Shown(hidden=(PRIV,), collections=("col-open",))
    rows = await store_exports.export_memory_records(
        ORG, "user_id", "u-42", include_tombstoned=False, limit=10, shown=shown, ch=_CH()
    )
    assert len(rows) == 1
    assert rows[0]["record_id"] == "00000000-0000-0000-0000-000000000030"
    assert rows[0]["schema_id"] == "00000000-0000-0000-0000-000000000010"
    assert rows[0]["memory_id"] == "00000000-0000-0000-0000-000000000020"
    [(sql, params, settings_used)] = sent
    assert "FROM loom.memory_records FINAL" in sql
    assert "tombstoned_at IS NULL AND status != 'tombstoned'" in sql
    assert "ORDER BY namespace, schema_name, memory_key, record_id" in sql
    assert settings_used == FINAL_SKIPS_RESERVED
    assert params["shown_hidden"] == [PRIV] and params["shown_collections"] == ["col-open"]
