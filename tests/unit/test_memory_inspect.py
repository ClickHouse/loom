"""memory.inspect — one user, agent or session's rows, kept apart from the rest.

The `own` and `others` views split the namespace on the subject's identity column; the
column is one of three fixed names and the id is bound; the unset sentinel names no one;
the activity counts leave out inspector calls and say when the ledger keeps less than
the window; the extraction policy is read only for the org's admin or an admin of the
namespace; a failed section is
reported in `skipped`, and a view whose counts failed is not complete; the excerpt
comes from the listed rows' previews; a listed decision names the class its record is
read by, and a `high` one carries no people and no check flag; over MCP a view's type
and tag names are fenced; nothing is written.
"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_inspect import MemoryInspectInput
from server.memory.app import inspect as mi
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store.inspect import excerpt
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_decision_trust import (  # noqa: F401 — the fixtures
    _classed_record,
    _minute,
    records,
)
from tests.unit.test_decision_trust import reads as trust_reads  # noqa: F401 — the fixture

T0, T1 = datetime(2026, 1, 1), datetime(2026, 1, 2)
MID = "00000000-0000-0000-0000-000000000001"


def _counts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    own = " = {id:String}" in sql
    return [
        {
            "memory_type": "semantic",
            "status": "active",
            "source_class": "asserted",
            "rows": 2 if own else 5,
            "first_at": T0,
            "last_at": T1,
        },
        {
            "memory_type": "episodic",
            "status": "superseded",
            "source_class": "derived",
            "rows": 1,
            "first_at": T0,
            "last_at": T0,
        },
    ]


def _newest(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "memory_key": "deploy/window",
            "id": MID,
            "version": 7,
            "memory_type": "semantic",
            "status": "active",
            "source_class": "asserted",
            "agent": "bot",
            "user_id": "u1",
            "session_id": "-",
            "actor": "process:bot",
            "updated_at": T1,
            "sensitivity": "",
        }
    ]


def _ch(
    tags: Any = None, counts: Any = _counts, retention: Any = 0, newest: Any = _newest
) -> RecordingCH:
    retention_rows = retention if callable(retention) else [{"retention_days": retention}]
    return (
        RecordingCH()
        .on("FROM loom.namespaces FINAL", retention_rows)
        .on("GROUP BY memory_type, status, source_class", counts)
        .on("GROUP BY tag ORDER BY rows DESC", tags or [{"tag": "deploy", "rows": 2}])
        .on("AS item_count", [{"category_id": "c1", "item_count": 1}])
        .on("FROM loom.memory_categories FINAL", [{"category_id": "c1", "rows": 1}])
        .on("ORDER BY updated_at DESC", newest)
        .on(
            "value_preview",
            [{"id": MID, "version": 7, "value_preview": '"Deploys on Tuesdays."', "cut": False}],
        )
        .on("FROM loom.memory_versions", [{"id": MID, "versions": 3}])
        .on(
            "FROM loom.agent_events",
            [
                {
                    "operation": "memory.search",
                    "calls": 4,
                    "succeeded": 3,
                    "first_at": T0,
                    "last_at": T1,
                }
            ],
        )
        .on("FROM loom.namespace_guides", [])
        .on(
            "FROM loom.categories FINAL",
            [{"category_id": "c1", "name": "decisions", "description": ""}],
        )
    )


@pytest.fixture(autouse=True)
def cited(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[tuple[str, ...]], Any]]:
    """The reports' citation read: the hash memory.get serves for version 7 of each row,
    named by its whole identity. Each call's refs and scope are kept."""
    calls: list[tuple[list[tuple[str, ...]], Any]] = []

    async def revisions_for(org: str, ns: str, samples: Any, *, scope: Any) -> Any:
        refs = [tuple(s[c] for c in mi.IDENTITY) for s in samples]
        calls.append((refs, scope))
        return {ref: {"version": 7, "content_sha256": "a" * 64} for ref in refs}

    monkeypatch.setattr(mi, "revisions_for", revisions_for)
    return calls


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    fake = _ch()
    fake.strict = False
    return fake.install(monkeypatch, "server.identity.app.namespace_catalog")


def _inp(**kw: Any) -> MemoryInspectInput:
    return MemoryInspectInput(
        **{"org": "o", "namespace": "ns", "subject": "user", "id": "u1", **kw}
    )


@pytest.mark.parametrize("sentinel", ["-", "*", " ", ""])
def test_the_unset_sentinel_names_no_one(sentinel: str) -> None:
    with pytest.raises(ValidationError):
        _inp(id=sentinel)


def test_registered_read_only_for_viewers() -> None:
    op = OPERATIONS_BY_NAME["memory.inspect"]
    assert op.read_only and op.required_role.name == "VIEWER"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "column"), [("user", "user_id"), ("agent", "agent"), ("session", "session_id")]
)
async def test_own_and_others_split_on_the_subjects_column(
    ch: RecordingCH, subject: str, column: str
) -> None:
    out = await mi.handle_memory_inspect(_inp(subject=subject, id="x1"))
    assert out.own.live_rows == 3 and out.others.live_rows == 6
    assert out.own.definition == mi._DEFINITIONS[subject][0]
    assert out.others.definition == mi._DEFINITIONS[subject][1]
    # The definitions say the exact names in words; `refs` carries them (a name that is a
    # plain word, such as `agent`, may be said as one).
    assert out.own.refs == out.others.refs == mi._DEFINITION_REFS[subject]
    text = out.own.definition + out.others.definition
    assert not any(r in text for r in out.own.refs if not r.isalpha())
    reads = [s for s in ch.statements("FROM loom.memory FINAL") if "memory_categories" not in s.sql]
    assert reads
    for s in reads:
        assert f"{column} = {{id:String}}" in s.sql or f"{column} != {{id:String}}" in s.sql
        assert s.params["id"] == "x1" and "x1" not in s.sql
    calls = ch.statements("FROM loom.agent_events")[0]
    assert f"{column} = {{id:String}}" in calls.sql


@pytest.mark.asyncio
async def test_a_view_counts_lists_and_cites(ch: RecordingCH, cited: list[Any]) -> None:
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    own = out.own
    assert [(c.name, c.rows) for c in own.by_type] == [("semantic", 2), ("episodic", 1)]
    assert [(c.name, c.rows) for c in own.by_status] == [("active", 2), ("superseded", 1)]
    assert [(c.name, c.rows) for c in own.top_tags] == [("deploy", 2)]
    assert [(c.name, c.rows) for c in own.categories] == [("decisions", 1)]
    assert out.settings.categories_registered == 1 and out.skipped == []
    assert (own.first_updated_at, own.last_updated_at) == (T0, T1)
    row = own.newest[0]
    assert (row.memory_id, row.version, row.versions, row.actor) == (MID, 7, 3, "process:bot")
    # The hash is the one memory.get serves, from the reports' citation read, which names
    # the row by its whole identity (the sort key), not by id.
    assert row.content_sha256 == "a" * 64 and row.sensitivity == ""
    # The citation read takes the request's scope (the whole namespace with no auth bound).
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    assert cited[0] == ([("bot", "u1", "-", "deploy/window")], WHOLE_NAMESPACE)
    # The excerpt is the decoded preview of the listed version, read for that row only.
    assert row.excerpt == "Deploys on Tuesdays."
    # The newest rows break a tie by the whole identity, as memory.list does.
    located = ch.statements("ORDER BY updated_at DESC")
    assert len(located) == 2  # one per view
    for s in located:
        assert "ORDER BY updated_at DESC, memory_key, agent, user_id, session_id" in s.sql
    previews = ch.statements("value_preview")
    assert len(previews) == 2  # one per view
    for preview in previews:
        assert preview.params["pairs"] == [(MID, 7)] and "FINAL" not in preview.sql
    # One row listed of three: not a complete listing.
    assert own.complete is False
    assert not ch.inserted("memory") and not ch.statements(kind="execute")


@pytest.mark.asyncio
async def test_no_samples_asked_reads_no_rows(ch: RecordingCH) -> None:
    out = await mi.handle_memory_inspect(_inp(sample_limit=0))
    assert out.own.newest == [] and out.own.complete is False
    assert not ch.statements("ORDER BY updated_at DESC")


@pytest.mark.asyncio
async def test_activity_leaves_out_inspectors_and_names_the_retention_gap(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "retention_agent_events_days", 3)
    out = await mi.handle_memory_inspect(_inp(window_seconds=7 * 86400))
    assert [(c.operation, c.calls, c.succeeded) for c in out.activity.calls] == [
        ("memory.search", 4, 3)
    ]
    assert "kept for 3 days" in out.activity.gap
    s = ch.statements("FROM loom.agent_events")[0]
    assert s.params["skip"] == ["loom-ui", "loom-assistant", "loom-cli-inspect"]

    monkeypatch.setattr(settings, "retention_agent_events_days", 0)
    assert (await mi.handle_memory_inspect(_inp())).activity.gap == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("own", "deployment", "gap"),
    [(3, 0, "kept for 3 days"), (30, 3, ""), (0, 3, "kept for 3 days"), (1, 0, "kept for 1 day,")],
)
async def test_the_namespaces_own_retention_wins_for_the_gap(
    monkeypatch: pytest.MonkeyPatch, own: int, deployment: int, gap: str
) -> None:
    from server.settings import settings

    fake = _ch(retention=own)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    monkeypatch.setattr(settings, "retention_agent_events_days", deployment)
    out = await mi.handle_memory_inspect(_inp(window_seconds=7 * 86400))
    assert (gap in out.activity.gap) if gap else out.activity.gap == ""


@pytest.mark.asyncio
async def test_an_unread_retention_claims_no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    fake = _ch(retention=_boom)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    monkeypatch.setattr(settings, "retention_agent_events_days", 3)
    out = await mi.handle_memory_inspect(_inp(window_seconds=7 * 86400))
    assert out.activity.gap == "" and "activity.retention: RuntimeError" in out.skipped


@pytest.mark.asyncio
async def test_a_section_skipped_is_in_degraded_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """`degraded` is the one field a client checks: the section `skipped` already names
    is listed there as well."""
    from server.observability import degradations
    from server.settings import settings

    fake = _ch(retention=_boom)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    monkeypatch.setattr(settings, "retention_agent_events_days", 3)
    degradations.begin()
    out = await mi.handle_memory_inspect(_inp(window_seconds=7 * 86400))
    assert "activity.retention: RuntimeError" in out.skipped
    assert (
        "memory.inspect: section_skipped (activity.retention: RuntimeError)"
        in degradations.current()
    )


@pytest.mark.asyncio
async def test_the_extraction_policy_is_read_only_for_the_orgs_admin_or_the_namespaces(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def policy(org: str, namespace: str) -> str:
        return "Never store card numbers."

    monkeypatch.setattr("server.memory.app.extraction_policy.effective", policy)
    org_admin = {"value": True}

    async def _org_admin(org: str) -> bool:
        return org_admin["value"]

    async def admin(org: str, ns: str, role: Any) -> bool:
        assert role.name == "ADMIN"
        return True

    async def viewer(*a: Any, **k: Any) -> bool:
        return False

    monkeypatch.setattr("server.memory.app.extraction_policy._org_admin", _org_admin)
    monkeypatch.setattr("server.memory.app.extraction_policy.row_in_scope", viewer)
    out = await mi.handle_memory_inspect(_inp())
    assert out.settings.extraction_policy == "Never store card numbers."

    # Not the org's admin, and an admin of the namespace.
    org_admin["value"] = False
    monkeypatch.setattr("server.memory.app.extraction_policy.row_in_scope", admin)
    out = await mi.handle_memory_inspect(_inp())
    assert out.settings.extraction_policy == "Never store card numbers."

    monkeypatch.setattr("server.memory.app.extraction_policy.row_in_scope", viewer)
    out = await mi.handle_memory_inspect(_inp())
    assert out.settings.extraction_policy is None
    assert "an admin of the namespace" in out.settings.extraction_policy_unavailable
    assert out.settings.extraction_instructions.startswith(
        "Each request that extracts memories from messages may send extraction instructions;"
    )
    # The text says it in words; the op and argument ride the refs.
    refs = out.settings.extraction_instructions_refs
    assert refs == ["memory.set_from_messages", "extraction_instructions"]
    assert not any(r in out.settings.extraction_instructions for r in refs)


@pytest.mark.asyncio
async def test_an_admin_whose_policy_read_fails_is_told_so(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def admin(*a: Any, **k: Any) -> bool:
        return True

    async def unreadable_policy(org: str, namespace: str) -> str:
        # What effective() raises when this process's copy is too old to trust.
        from server.llm import customer

        raise customer.SwitchUnread("policy read failed")

    monkeypatch.setattr("server.memory.app.extraction_policy.row_in_scope", admin)
    monkeypatch.setattr("server.memory.app.extraction_policy.effective", unreadable_policy)
    out = await mi.handle_memory_inspect(_inp())
    assert out.settings.extraction_policy is None
    assert out.settings.extraction_policy_unavailable == "the policy could not be read"
    assert "settings.extraction_policy: SwitchUnread" in out.skipped


@pytest.mark.asyncio
async def test_an_unreadable_grant_withholds_the_policy_and_says_so(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import authz, fail_closed
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import request_work
    from server.operations.base import Role

    async def unreadable_grants(*a: Any, **k: Any) -> None:
        # What check_authorized does when the grant read fails: note it, then refuse.
        fail_closed.note_unreadable()
        e = PermissionError("grants unreadable")
        e.unverified = True  # type: ignore[attr-defined]
        raise e

    monkeypatch.setattr(authz, "check_authorized", unreadable_grants)
    set_current_auth(
        AuthInfo(
            subject="a", org="o", namespaces=("ns",), roles=(Role.VIEWER,), is_service_account=False
        )
    )
    request_work.begin()
    out = await mi.handle_memory_inspect(_inp())
    assert out.settings.extraction_policy is None
    assert out.settings.extraction_policy_unavailable == "the caller's access could not be read"
    # The refusal it could not verify marks the request the server's.
    assert fail_closed.answered_unverified()
    assert "settings.extraction_policy: the caller's access was unreadable" in out.skipped


@pytest.mark.asyncio
async def test_a_failed_read_noted_earlier_is_not_blamed_on_the_admin_check(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import authz, fail_closed
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import request_work
    from server.operations.base import Role

    async def not_an_admin(*a: Any, **k: Any) -> None:
        raise PermissionError("not an org admin")

    monkeypatch.setattr(authz, "check_authorized", fail_closed.marks_unverified(not_an_admin))
    set_current_auth(
        AuthInfo(
            subject="a", org="o", namespaces=("ns",), roles=(Role.VIEWER,), is_service_account=False
        )
    )
    request_work.begin()
    # An earlier check in the request noted a failed read and still let the caller in.
    fail_closed.note_unreadable()
    out = await mi.handle_memory_inspect(_inp())
    assert out.settings.extraction_policy_unavailable == (
        "only the org's admin or an admin of the namespace reads the extraction rules"
    )
    assert not any(s.startswith("settings.extraction_policy") for s in out.skipped)
    assert not fail_closed.answered_unverified()


@pytest.mark.asyncio
async def test_a_high_sensitivity_row_lists_no_excerpt_and_no_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def high(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{**_newest(sql, params)[0], "sensitivity": "high"}]

    async def withheld(org: str, ns: str, samples: Any, *, scope: Any) -> Any:
        # live_revisions gives a high-sensitivity row no hash.
        return {
            tuple(s[c] for c in mi.IDENTITY): {"version": 7, "content_sha256": ""} for s in samples
        }

    fake = _ch(newest=high)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    monkeypatch.setattr(mi, "revisions_for", withheld)
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    (row,) = out.own.newest
    assert row.memory_id == MID and row.excerpt == "" and row.content_sha256 == ""
    # No preview is read for it.
    assert not fake.statements("value_preview")


@pytest.mark.asyncio
@pytest.mark.usefixtures("trust_reads")
@pytest.mark.parametrize(
    ("row_class", "record_class", "named"),
    [
        ("derived", "external", "external"),
        ("asserted", "imported", "imported"),
        # A row that stores no class is read as copied text, `imported` over `external`.
        ("", "external", "imported"),
        ("", "derived", "imported"),
        # A record that stores no class, and no record: the class the row stores.
        ("", "", ""),
        ("", None, ""),
        ("derived", None, "derived"),
    ],
)
async def test_a_listed_decision_names_the_class_its_record_is_read_by(
    monkeypatch: pytest.MonkeyPatch,
    records: SimpleNamespace,  # noqa: F811
    row_class: str,
    record_class: str | None,
    named: str,
) -> None:
    """A decision row among the newest, with the people of its writer's active record.
    Fails when the row serves the people of a record a copy wrote under the class it
    stores, when a row that stores no class is named `external` under such a record, or
    when a row with no record, or one whose record stores no class, names another class
    than the one it stores."""
    listed = {"memory_type": "decision", "source_class": row_class, "org": "o", "namespace": "ns"}

    def decision(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [_newest(sql, params)[0] | listed]

    if record_class is not None:
        records.by_ns = {"ns": [_classed_record(decision("", {})[0], record_class)]}
    fake = _ch(newest=decision)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    (row,) = out.own.newest
    assert row.source_class == named
    assert row.owner == (None if record_class is None else "Ben Lee")
    assert records.calls == [("ns", ["deploy/window"])] * 2  # one read per view


@pytest.mark.asyncio
@pytest.mark.parametrize("sensitivity", ["high", ""])
async def test_a_listed_high_decision_carries_no_people_and_no_check_flag(
    monkeypatch: pytest.MonkeyPatch,
    trust_reads: SimpleNamespace,  # noqa: F811
    records: SimpleNamespace,  # noqa: F811
    sensitivity: str,
) -> None:
    """A mined decision among the newest, as the store lists it: its edge flags a word of
    its outcome, and its active record, which a copy wrote, names who decided, who owns it
    and when it is due. The view lists a `high` row without an excerpt and writes no audit
    row. Fails when the handler lists a `high` decision with its people, a check flag or
    its record's class, or one that is not `high` without them."""
    mined = {"agent": EXTRACTOR_AGENT, "user_id": "-", "session_id": "-"}
    listed = {"memory_type": "decision", "source_class": "derived", "org": "o", "namespace": "ns"}
    listed |= {**mined, "sensitivity": sensitivity}

    def decision(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [_newest(sql, params)[0] | listed]

    _minute(trust_reads, records, decision("", {})[0] | {"memory_id": MID})
    fake = _ch(newest=decision)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    (row,) = out.own.newest
    assert (row.memory_id, row.memory_key, row.memory_type) == (MID, "deploy/window", "decision")
    assert (row.sensitivity, row.origin) == (sensitivity, "meeting")
    people = (row.decision_maker, row.owner, row.due)
    if sensitivity == "high":
        assert (people, row.check_flags, row.source_class) == ((None, None, None), [], "derived")
    else:
        assert people == ("Ana Ruiz", "Ben Lee", date(2026, 12, 1))
        assert [f.text for f in row.check_flags or []] == ["18"]
        assert row.source_class == "external"


@pytest.mark.usefixtures("trust_reads")
@pytest.mark.parametrize("recorded", [False, True], ids=["no_record", "a_record_with_no_class"])
@pytest.mark.parametrize("explain", [False, True], ids=["lean", "whole"])
def test_a_newest_row_that_stores_no_class_is_fenced_as_copied_text_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    records: SimpleNamespace,  # noqa: F811
    recorded: bool,
    explain: bool,
) -> None:
    """A decision row among the newest whose memory stores no class, with no record and
    under a record that stores none, read over MCP. The row names the class it stores, '',
    which a lean answer leaves out, and the fence reads it as copied text, as `memory.get`
    names `imported` for the same row: its excerpt, its type and its record's people are
    fenced as data in the text block and in `structuredContent`. Fails when any of them
    reaches a model as written, or when the row names another class than the one stored."""
    import json

    from server.memory.domain import prompt_fence
    from server.transport import mcp_tools
    from tests.unit.test_untrusted_fence import _claude_code

    nonce = "0a1b2c3d"
    listed = {"memory_type": "decision", "source_class": "", "org": "o", "namespace": "team"}

    def decision(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [_newest(sql, params)[0] | listed]

    if recorded:
        records.by_ns = {"team": [_classed_record(decision("", {})[0], "")]}
    fake = _ch(newest=decision)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    monkeypatch.setattr(prompt_fence, "new_nonce", lambda *parts: nonce)
    call = _claude_code(monkeypatch)
    try:
        asked = {"subject": "user", "id": "u1", "sample_limit": 1, "explain": explain}
        result = call("loom_memory_inspect", asked)
    finally:
        mcp_tools._INSTRUCTED.clear()

    fenced = {"excerpt": "Deploys on Tuesdays.", "memory_type": "decision"}
    if recorded:
        fenced |= {"decision_maker": "Ana Ruiz", "owner": "Ben Lee"}
    note, _, text = result["content"][0]["text"].partition("\n")
    assert note == prompt_fence.UNTRUSTED_NOTE
    for sent in (result["structuredContent"], json.loads(text)):
        for view in ("own", "others"):
            (row,) = sent[view]["newest"]
            assert {k: row.get(k) for k in fenced} == {
                k: prompt_fence.fence_data(k, v, nonce) for k, v in fenced.items()
            }
            assert row.get("source_class", "") == "" and ("source_class" in row) is explain
            assert row.get("decision_maker_basis") == ("asserted" if recorded else None)


@pytest.mark.parametrize(
    "counted",
    ["imported", "external", "", "asserted"],
    ids=["imported", "external", "no_class", "written_in_loom"],
)
@pytest.mark.parametrize("explain", [False, True], ids=["lean", "whole"])
def test_a_view_s_type_and_tag_names_are_fenced_over_mcp(
    monkeypatch: pytest.MonkeyPatch, counted: str, explain: bool
) -> None:
    """A view counts its rows by memory type and by tag over rows of every class and names
    no class per count, read over MCP. Each type and tag a writer chose is fenced as data,
    in the text block and in `structuredContent`, whichever class the counted rows store,
    a name shaped like a fence marker inside its block; one of Loom's own type names, a
    status, a class and a category are served as written, a tag of such a name is fenced,
    and every count is the view's. The handler's answer, which HTTP sends, holds every
    name as written. Fails when a type or a tag a writer chose is served as written over
    MCP, or when another count's name is fenced."""
    import asyncio
    import json

    from server.memory.domain import prompt_fence
    from server.transport import mcp_tools
    from tests.unit.test_untrusted_fence import (
        _MARKED_NAME,
        _OWN_TYPE,
        _WRITER_S_TAG,
        _WRITER_S_TYPE,
        _claude_code,
        _count_name,
    )

    nonce = "0a1b2c3d"
    types = [(_WRITER_S_TYPE, 3), (_OWN_TYPE, 2), (_MARKED_NAME, 1)]
    tags = [(_WRITER_S_TAG, 3), (_OWN_TYPE, 2), (_MARKED_NAME, 1)]

    def counts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        row = {"status": "active", "source_class": counted, "first_at": T0, "last_at": T1}
        return [row | {"memory_type": kind, "rows": n} for kind, n in types]

    fake = _ch(tags=[{"tag": tag, "rows": n} for tag, n in tags], counts=counts)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    answered = asyncio.run(mi.handle_memory_inspect(_inp(sample_limit=0)))
    for view in (answered.own, answered.others):
        assert [(c.name, c.rows) for c in view.by_type] == types
        assert [(c.name, c.rows) for c in view.top_tags] == tags

    monkeypatch.setattr(prompt_fence, "new_nonce", lambda *parts: nonce)
    call = _claude_code(monkeypatch)
    try:
        asked = {"subject": "user", "id": "u1", "sample_limit": 0, "explain": explain}
        result = call("loom_memory_inspect", asked)
    finally:
        mcp_tools._INSTRUCTED.clear()

    text = result["content"][0]["text"]
    body = text.removeprefix(prompt_fence.UNTRUSTED_NOTE + "\n")
    for sent in (result["structuredContent"], json.loads(body)):
        for view in ("own", "others"):
            served = sent[view]
            assert served["by_type"] == [
                {"name": _count_name("name", kind), "rows": n} for kind, n in types
            ]
            assert served["top_tags"] == [
                {"name": _count_name("name", tag, tag=True), "rows": n} for tag, n in tags
            ]
            assert served["by_status"] == [{"name": "active", "rows": 6}]
            assert served["categories"] == [{"name": "decisions", "rows": 1}]
            if counted:
                assert served["by_source_class"] == [{"name": counted, "rows": 6}]
    assert text != body  # the line that says what the markers mean opens the text block


def test_the_least_budget_a_refusal_names_serves_the_views_with_their_names_fenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The views read over MCP under a reply budget (`reply_chars`). The reply is measured
    as it is sent, each type and tag a writer chose in its data block under the line that
    says what the markers mean: a budget below that is refused, and the least the refusal
    names, sent back as `reply_chars`, serves both views whole within it, their names
    fenced. Fails when the reply is measured with its names as written, so that the least
    is refused again or the reply sent is longer than it."""
    from server.memory.domain import prompt_fence
    from server.transport import mcp_tools
    from tests.unit.test_untrusted_fence import (
        _WRITER_S_TAG,
        _WRITER_S_TYPE,
        NONCE,
        _claude_code,
        _count_name,
        _sent_size,
    )

    def counts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        row = {"status": "active", "source_class": "", "first_at": T0, "last_at": T1}
        return [row | {"memory_type": _WRITER_S_TYPE, "rows": 3}]

    fake = _ch(tags=[{"tag": _WRITER_S_TAG, "rows": 3}], counts=counts)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    monkeypatch.setattr(prompt_fence, "new_nonce", lambda *parts: NONCE)
    call = _claude_code(monkeypatch)
    asked = {"subject": "user", "id": "u1", "sample_limit": 0}
    try:
        refused = call("loom_memory_inspect", asked | {"reply_chars": 300})
        least = refused["structuredContent"]["min_reply_chars"]
        served = call("loom_memory_inspect", asked | {"reply_chars": least})
    finally:
        mcp_tools._INSTRUCTED.clear()

    assert refused["isError"] and refused["structuredContent"]["reason"] == "reply_budget_too_small"
    assert not served.get("isError") and _sent_size(served) <= least
    assert served["content"][0]["text"].startswith(prompt_fence.UNTRUSTED_NOTE)
    for view in ("own", "others"):
        sent = served["structuredContent"][view]
        assert sent["by_type"] == [{"name": _count_name("name", _WRITER_S_TYPE), "rows": 3}]
        assert sent["top_tags"] == [
            {"name": _count_name("name", _WRITER_S_TAG, tag=True), "rows": 3}
        ]


@pytest.mark.asyncio
async def test_a_row_whose_preview_was_not_read_is_left_out_and_the_view_is_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The view's three live rows are located: one whose preview is read, one whose
    located version the preview read does not return (merged away or erased after the
    locate) and one high row, whose preview is never read. Fails when the unread row is
    listed with an empty excerpt, which is how a high row reads, when the high row is
    left out with it, or when the view claims to list every row."""
    moved_id, high_id = MID[:-1] + "2", MID[:-1] + "3"

    def located(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        (row,) = _newest(sql, params)
        return [
            row,
            {**row, "memory_key": "deploy/freeze", "id": moved_id, "version": 5},
            {**row, "memory_key": "deploy/key", "id": high_id, "version": 3, "sensitivity": "high"},
        ]

    fake = _ch(newest=located)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    out = await mi.handle_memory_inspect(_inp(sample_limit=3))
    assert [(r.memory_key, r.excerpt) for r in out.own.newest] == [
        ("deploy/window", "Deploys on Tuesdays."),
        ("deploy/key", ""),
    ]
    assert out.own.live_rows == 3 and out.own.complete is False
    for preview in fake.statements("value_preview"):
        assert preview.params["pairs"] == [(MID, 7), (moved_id, 5)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head",
    [
        {"version": 8, "redacted_at": None},  # revised
        {"version": 7, "redacted_at": T1},  # redacted in place
        None,  # deleted
    ],
)
async def test_a_row_the_authority_no_longer_serves_is_not_listed(
    monkeypatch: pytest.MonkeyPatch, head: dict[str, Any] | None
) -> None:
    """Under Postgres a row ClickHouse still shows, deleted, revised or redacted in the
    authority, is left out, and its preview is not read."""
    from server.core import pg
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    def located(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{**_newest(sql, params)[0], "org": "o", "namespace": "ns", "redacted_at": None}]

    async def heads_by_keys(keys: Any) -> dict[Any, Any]:
        return {k: head for k in keys if head is not None}

    fake = _ch(newest=located)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")

    async def published(*_: object, **_kw: object) -> bool:
        return False  # ClickHouse holds every commit

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(pg_validation, "admit", published)
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    assert out.own.newest == []
    assert not fake.statements("value_preview")


@pytest.mark.asyncio
async def test_the_listed_rows_are_recorded_in_the_exposure_ledger(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(mi, "record_exposure", lambda **kw: rows.append(kw))
    await mi.handle_memory_inspect(_inp(sample_limit=1))
    (row,) = rows
    assert row["operation"] == "memory.inspect" and row["keys"] == ["deploy/window"] * 2
    assert (row["org"], row["namespace"], row["top_k"]) == ("o", "ns", 2)

    # Nothing listed: no keys, which the ledger writes no row for.
    rows.clear()
    await mi.handle_memory_inspect(_inp(sample_limit=0))
    assert [r["keys"] for r in rows] == [[]]


@pytest.mark.asyncio
async def test_a_row_revised_between_reads_is_listed_without_a_hash(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def moved_on(org: str, ns: str, samples: Any, *, scope: Any) -> Any:
        return {
            tuple(s[c] for c in mi.IDENTITY): {"version": 8, "content_sha256": "b" * 64}
            for s in samples
        }

    monkeypatch.setattr(mi, "revisions_for", moved_on)
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    (row,) = out.own.newest
    assert row.version == 7 and row.content_sha256 == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read", "needle", "extra"),
    [
        ("view_counts", "GROUP BY memory_type, status, source_class", {}),
        ("view_tags", "GROUP BY tag ORDER BY rows DESC", {"limit": 5}),
        ("view_categories", "FROM loom.memory_categories FINAL", {}),
        ("view_newest", "ORDER BY updated_at DESC", {"limit": 5}),
    ],
)
async def test_every_read_that_selects_rows_applies_its_scope(
    ch: RecordingCH, read: str, needle: str, extra: dict[str, Any]
) -> None:
    from server.identity.domain.read_scope import ReadFilters

    narrowed = ReadFilters(scope="own_user", user_id="u9", session_id=None)
    await getattr(mi.store, read)("o", "ns", "agent", "bot", "others", scope=narrowed, **extra)
    (s,) = ch.statements(needle)
    assert "user_id = {" in s.sql and "u9" in s.params.values()


@pytest.mark.asyncio
async def test_a_failed_section_is_skipped_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ch(tags=_boom)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    out = await mi.handle_memory_inspect(_inp())
    assert "own.tags: RuntimeError" in out.skipped and "others.tags: RuntimeError" in out.skipped
    assert out.own.top_tags == [] and out.own.live_rows == 3


@pytest.mark.asyncio
async def test_a_view_whose_counts_failed_is_not_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ch(counts=_boom)
    fake.strict = False
    fake.install(monkeypatch, "server.identity.app.namespace_catalog")
    out = await mi.handle_memory_inspect(_inp())
    assert "own.counts: RuntimeError" in out.skipped
    assert out.own.live_rows == 0 and len(out.own.newest) == 1 and out.own.complete is False


@pytest.mark.parametrize(
    ("preview", "text"),
    [
        ('"Prefers email."', "Prefers email."),
        ('{"a": 1}', '{"a": 1}'),
        # A preview cut inside a long string, and one cut inside an escape.
        ('"line one\\nline two', "line one\nline two"),
        ('"caf\\u00e', "caf"),
        # Cut between the two escapes of an emoji: the half is dropped.
        ('"ok \\ud83d\\ude00 \\ud83d\\ude', "ok \U0001f600 "),
    ],
)
def test_the_excerpt_decodes_a_cut_preview(preview: str, text: str) -> None:
    assert excerpt(preview, cut=True) == text


@pytest.mark.parametrize(
    ("preview", "text"),
    [('"Prefers email."', "Prefers email."), ('"Yes" ok.', '"Yes" ok.'), ("plain", "plain")],
)
def test_an_uncut_preview_is_decoded_whole_or_kept(preview: str, text: str) -> None:
    assert excerpt(preview, cut=False) == text


def _boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    raise RuntimeError("read failed")


@pytest.mark.asyncio
async def test_an_unpublished_projection_reads_on_and_says_so(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, a Postgres that does not answer the wait does not fail the report:
    its sections are read from ClickHouse and `skipped` names the projection."""
    from server.core import pg
    from server.memory.app.search import pg_validation

    async def down(*_: object, **_kw: object) -> bool:
        raise pg.PostgresUnavailableError()

    monkeypatch.setattr(pg_validation, "admit", down)
    out = await mi.handle_memory_inspect(_inp(sample_limit=1))
    assert [s.split(": ")[:2] for s in out.skipped] == [["projection", "POSTGRES_UNAVAILABLE"]]
    assert out.own.newest
    # Read short of what the namespace committed, neither view is the whole of it.
    assert not out.own.complete and not out.others.complete
