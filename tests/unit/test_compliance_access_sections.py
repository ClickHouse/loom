"""The evidence pack's access sections read what the caller's own reads answer: each read
through its op's gate at its role, leaving a restricted namespace's access row, the
namespaces in scope in name order, a refused one adding no row and no mark, a refusal
that could not be verified stopping the pack, each estimate read from one page, and rows
out of scope, idle namespaces or another org's activity leaving every file
byte-identical."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, context, fail_closed, sharing
from server.auth.context import set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.core import ch
from server.core.errors import BackendUnavailableError
from server.core.grant_cache import GrantMap
from server.insights.app import compliance_sections as sections
from server.operations import registry
from server.operations.base import Role
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._compliance_world import ACCESS, World, pack_files, section_pages
from tests.unit._evidence_pack import SINCE, UNTIL, capture
from tests.unit.principals import principal

WINDOW = sections.Window(SINCE, UNTIL)


class _In(BaseModel):
    org: str
    namespace: str = ""
    limit: int = 1


class _Out(BaseModel):
    rows: list[str]


@dataclass
class _Op:
    name: str
    input_model: type[BaseModel]
    handler: Any
    required_role: Role
    deployment_scoped: bool = False
    row_scoped: bool = False


async def test_a_read_passes_its_ops_gate_before_its_handler(monkeypatch) -> None:
    """The gate at the op's role, with its scope flags, on the namespace named (none for a
    read of the org), then the access row of a namespace it admits; a refusal by the gate
    or the handler answers None, and any other failure raises."""
    checked: list[tuple[Any, ...]] = []
    noted: list[tuple[str, str, str | None, str]] = []

    async def check(auth: Any, role: Role, org: str, namespace: str | None, **flags: Any) -> None:
        checked.append((role, org, namespace, flags))
        if namespace == "r1":
            raise PermissionError("no grant")

    async def note(auth: Any, *, op: str, org: str, namespace: str | None, transport: str) -> bool:
        noted.append((op, org, namespace, transport))
        return True

    async def handler(sent: _In) -> _Out:
        if sent.namespace == "boom":
            raise RuntimeError("store down")
        if sent.namespace == "hidden":
            raise PermissionError("not yours")
        return _Out(rows=[f"{sent.org}/{sent.namespace}/{sent.limit}"])

    op = _Op("x.list", _In, handler, Role.ADMIN, row_scoped=True)
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, "x.list", op)
    monkeypatch.setattr(sections.authz, "check_authorized", check)
    monkeypatch.setattr(sections, "note_restricted_access", note)
    assert await sections.answer("x.list", "acme", "team", limit=5) == {"rows": ["acme/team/5"]}
    assert checked == [
        (Role.ADMIN, "acme", "team", {"deployment_scoped": False, "row_scoped": True})
    ]
    assert noted == [("x.list", "acme", "team", "compliance.pack")]
    assert await sections.answer("x.list", "acme", None) == {"rows": ["acme//1"]}
    assert checked[-1][2] is None
    assert await sections.answer("x.list", "acme", "r1") is None
    assert await sections.answer("x.list", "acme", "hidden") is None
    assert [ns for _, _, ns, _ in noted] == ["team", None, "hidden"]  # r1 was refused
    with pytest.raises(RuntimeError, match="store down"):
        await sections.answer("x.list", "acme", "boom")


async def test_a_refusal_that_could_not_be_verified_stops_the_pack(monkeypatch) -> None:
    """A gate refusal made because a grant it needed could not be read
    (`fail_closed.marks_unverified`) is the server's failure, not a refusal of the caller:
    the read raises 503, so the plan refuses the pack naming the section and the stream
    stops, and no pack is signed without what the refusal hid."""
    from server.insights.app import compliance

    async def check(auth: Any, role: Role, org: str, namespace: str | None, **flags: Any) -> None:
        refused = PermissionError("grant unreadable")
        refused.unverified = True  # type: ignore[attr-defined]
        raise refused

    monkeypatch.setattr(sections.authz, "check_authorized", check)
    with pytest.raises(BackendUnavailableError):
        await sections.answer("grants.list", "acme", "team")
    with pytest.raises(BackendUnavailableError) as refused:
        await compliance._estimate("credentials", "acme", WINDOW)
    detail = refused.value.extra
    assert (detail["reason"], detail["section"]) == ("evidence_unavailable", "credentials")
    with pytest.raises(BackendUnavailableError):
        await section_pages("credentials")


async def test_an_answer_that_hid_a_row_for_a_failed_read_stops_the_pack(monkeypatch) -> None:
    """A handler that answered as if refused because a read its check needed failed
    (`fail_closed.note_answered_unverified`), there or in a task it gathered, raises 503
    with no request bag bound, as in the stream route; its statements are tagged as a step
    of the pack's, and the pack's own tag is back once it answers."""
    tags: list[str] = []

    async def check(auth: Any, role: Role, org: str, namespace: str | None, **flags: Any) -> None:
        return None

    async def note(auth: Any, **kw: Any) -> bool:
        return False

    async def hide() -> None:
        fail_closed.note_answered_unverified()

    async def handler(sent: _In) -> _Out:
        tags.append(ch.current_query_tag())
        ch.set_query_tag("x.list")  # as a handler names its own tag
        if sent.namespace == "hid":
            await hide()
        elif sent.namespace == "gathered":
            await asyncio.gather(hide())
        return _Out(rows=[sent.namespace])

    monkeypatch.setitem(
        registry.OPERATIONS_BY_NAME, "x.list", _Op("x.list", _In, handler, Role.ADMIN)
    )
    monkeypatch.setattr(sections.authz, "check_authorized", check)
    monkeypatch.setattr(sections, "note_restricted_access", note)
    with ch.query_tag("compliance.pack.grants r-1"):
        assert await sections.answer("x.list", "acme", "team") == {"rows": ["team"]}
        assert ch.current_query_tag() == "compliance.pack.grants r-1"
        for hid in ("hid", "gathered"):
            with pytest.raises(BackendUnavailableError, match="x.list"):
                await sections.answer("x.list", "acme", hid)
    assert tags == ["compliance.pack.grants r-1 x.list"] * 3


def _admin_of_acme() -> Any:
    return principal(Role.ORG_ADMIN, org="acme", namespaces=("*",), service_account=False)


@pytest.mark.parametrize("unread", ["classification", "restricted grant"])
@pytest.mark.parametrize("section", ["grants", "governance"])
async def test_a_scope_that_hid_namespaces_for_a_failed_read_stops_the_plan(
    monkeypatch, unread: str, section: str
) -> None:
    """An org admin's scope that cannot tell the restricted set hides every namespace, and
    one whose grant on a restricted namespace was not read hides that namespace, neither
    failing: each refuses the plan with 503 `evidence_unavailable` naming the section,
    rather than a file without them."""
    from server.insights.app import compliance

    class _Directory:
        def restricted_code_namespaces(self, org: str) -> set[str]:
            if unread == "classification":
                raise ClassificationUnavailable(org)
            return set()

        async def restricted_set(self, org: str) -> frozenset[str]:
            return frozenset({"r1"})

        async def repositories(self, org: str) -> list[str]:
            return []

    async def unread_grant(
        auth: Any, role: Role, org: str, namespace: str, *, grants: GrantMap | None = None
    ) -> bool | None:
        fail_closed.note_unreadable()  # as a grant read that fails notes it
        return None

    async def none(*args: Any, **kw: Any) -> list[str]:
        return []

    async def never(*args: Any, **kw: Any) -> Any:
        raise AssertionError("no listing is read once the scope is not told")

    monkeypatch.setattr(context, "directory", lambda: _Directory())
    monkeypatch.setattr(authz, "restricted_verdict", unread_grant)
    monkeypatch.setattr(context.namespace_labels, "hidden_names", none)
    monkeypatch.setattr(sharing, "readable", none)
    monkeypatch.setattr(sections, "answer", never)
    set_current_auth(_admin_of_acme())
    try:
        with pytest.raises(BackendUnavailableError) as refused:
            await compliance._estimate(section, "acme", WINDOW)
    finally:
        set_current_auth(None)
    detail = refused.value.extra
    assert (detail["reason"], detail["section"]) == ("evidence_unavailable", section)
    assert str(refused.value.__cause__) == sections.SCOPE_UNREAD.format(org="acme")


async def test_a_pack_reads_its_namespaces_in_scope_once(monkeypatch) -> None:
    """The plan, the probe and the stream walk one list: read once for each org, by the
    first of the estimates run side by side, and again only after a read that failed."""
    reads: list[str] = []

    async def read(org: str) -> list[str]:
        reads.append(org)
        await asyncio.sleep(0)
        if len(reads) == 1:
            raise BackendUnavailableError("down")
        return ["team"]

    monkeypatch.setattr(sections, "_read_scope", read)
    sections.cache_scope_for_pack()
    with pytest.raises(BackendUnavailableError):
        await sections.in_scope("acme")
    both = await asyncio.gather(sections.in_scope("acme"), sections.in_scope("acme"))
    assert both == [["team"], ["team"]]
    assert await sections.in_scope("acme") == ["team"]
    assert reads == ["acme", "acme"]


def _team_world(world: World, org: str = "acme") -> None:
    world.serve(
        "admin.users",
        org,
        None,
        {
            "users": [
                {"subject": "ana@example.com", "grants": [{}, {}]},
                {"subject": "bo@example.com", "grants": [{}]},
            ],
            "total": 2,
        },
    )
    world.active[(org, "ana@example.com")] = datetime(2026, 1, 20, 8, tzinfo=UTC)
    world.serve(
        "grants.list",
        org,
        "team",
        {"rows": [{"subject": "ana@example.com", "role": "admin", "granted_by": "cli:root"}]},
        {
            "rows": [
                {"subject": "bo@example.com", "role": "viewer", "granted_by": "ana@example.com"}
            ]
        },
    )
    world.serve(
        "knowledge.source.list",
        org,
        "team",
        {"sources": [{"name": "wiki", "kind": "notion", "credential_mode": "shared"}]},
    )
    world.serve(
        "knowledge.legal_hold.list",
        org,
        "team",
        {"holds": [{"hold_id": "h1", "namespace": "team", "state": "active", "reason": "matter"}]},
    )


async def test_grants_walk_the_namespaces_in_name_order_with_each_persons_last_activity(
    monkeypatch,
) -> None:
    world = World().install(monkeypatch)
    world.namespaces["acme"] = ["team", "alpha"]
    _team_world(world)
    world.serve(
        "grants.list", "acme", "alpha", {"rows": [{"subject": "cy@example.com", "role": "writer"}]}
    )
    pages = await section_pages("grants")
    rows = [r for p in pages for r in p]
    assert [(r["namespace"], r["subject"], r["last_active"]) for r in rows] == [
        ("alpha", "cy@example.com", None),
        ("team", "ana@example.com", "2026-01-20T08:00:00Z"),
        ("team", "bo@example.com", None),
    ]
    read = [(ns, args.get("cursor")) for name, _, ns, args in world.calls if name == "grants.list"]
    assert read == [("alpha", None), ("team", None), ("team", "1")]
    # Every person's activity is read once, before the first namespace.
    assert world.activity_reads == ["acme"]
    # Two users with three grants between them: three rows' worth.
    assert await sections.READERS["grants"].estimate("acme", WINDOW) == 3 * 200


async def test_grants_read_the_orgs_activity_once_whatever_namespaces_hold_them(
    monkeypatch,
) -> None:
    """Namespaces past one batch, each naming its own person, read every person's activity
    in one read; a scope with no namespace reads none."""
    world = World().install(monkeypatch)
    names = [f"ns-{i}" for i in range(sections.NAMESPACE_READS * 2 + 1)]
    world.namespaces["acme"] = names
    for i, ns in enumerate(names):
        world.serve("grants.list", "acme", ns, {"rows": [{"subject": f"p{i}@example.com"}]})
    world.active[("acme", "p8@example.com")] = datetime(2026, 1, 20, 8, tzinfo=UTC)
    rows = [r for p in await section_pages("grants") for r in p]
    assert [r["namespace"] for r in rows] == names
    assert [r["last_active"] for r in rows] == [None] * 8 + ["2026-01-20T08:00:00Z"]
    assert world.activity_reads == ["acme"]
    assert [r for p in await section_pages("grants", "globex") for r in p] == []
    assert world.activity_reads == ["acme"]


async def test_a_folded_persons_activity_is_the_latest_under_any_of_their_spellings(
    monkeypatch,
) -> None:
    """A person the listing folds is one row naming their other spellings in `also`, and
    their last activity is the latest under any of them, a folded one alone included."""
    world = World().install(monkeypatch)
    world.namespaces["acme"] = ["team"]
    world.serve(
        "grants.list",
        "acme",
        "team",
        {
            "rows": [
                {"subject": "ana", "also": ["ana@example.com"], "role": "writer"},
                {"subject": "bo", "also": ["bo@example.com"], "role": "viewer"},
            ]
        },
    )
    world.active[("acme", "ana@example.com")] = datetime(2026, 1, 20, 8, tzinfo=UTC)
    world.active[("acme", "bo")] = datetime(2026, 1, 18, 8, tzinfo=UTC)
    world.active[("acme", "bo@example.com")] = datetime(2026, 1, 19, 8, tzinfo=UTC)
    rows = [r for p in await section_pages("grants") for r in p]
    assert [(r["subject"], r["also"], r["last_active"]) for r in rows] == [
        ("ana", ["ana@example.com"], "2026-01-20T08:00:00Z"),
        ("bo", ["bo@example.com"], "2026-01-19T08:00:00Z"),
    ]


async def test_a_withheld_last_activity_is_marked_on_every_grant_not_left_null(
    monkeypatch,
) -> None:
    """Where `admin.users` would withhold the last activity, each row says so beside its
    null `last_active`, so the file holds no null that reads as no activity; with the
    activity judged, no row carries the mark."""
    world = World().install(monkeypatch)
    world.namespaces["acme"] = ["team"]
    _team_world(world)
    rows = [r for p in await section_pages("grants") for r in p]
    assert not any("last_active_withheld" in r for r in rows)
    world.activity_withheld = True
    rows = [r for p in await section_pages("grants") for r in p]
    assert [(r["subject"], r["last_active"], r["last_active_withheld"]) for r in rows] == [
        ("ana@example.com", None, True),
        ("bo@example.com", None, True),
    ]


async def test_bots_list_the_registry_then_each_consent(monkeypatch) -> None:
    world = World().install(monkeypatch)
    world.registry = [{"name": "b1", "org": "acme"}, {"name": "x9", "org": "globex"}]
    world.bots["b1"] = {
        "name": "b1",
        "namespace_roles": ["team=viewer"],
        "audience": "aud",
        "key": True,
    }
    world.serve(
        "delegation.list",
        "acme",
        None,
        {
            "delegations": [
                {"consent_id": "c1", "bot": "b1", "person": "ana@example.com", "group": "g"}
            ]
        },
        {"delegations": [{"consent_id": "c2", "bot": "b1", "person": "bo@example.com"}]},
    )
    pages = await section_pages("bots")
    assert pages == [
        [{"name": "b1", "namespace_roles": ["team=viewer"], "key": True}],
        [{"consent_id": "c1", "bot": "b1", "person": "ana@example.com"}],
        [{"consent_id": "c2", "bot": "b1", "person": "bo@example.com"}],
    ]
    asked = [args for name, _, _, args in world.calls if name == "delegation.list"]
    assert [(a["scope"], a.get("cursor")) for a in asked] == [("org", None), ("org", "1")]
    # The estimate counts the bots and reads no consent.
    world.calls.clear()
    assert await sections.READERS["bots"].estimate("acme", WINDOW) == 1 * 300
    assert world.calls == []


async def test_bots_cut_each_bots_roles_to_the_view_of_an_org_admin_who_is_a_platform_admin(
    monkeypatch,
) -> None:
    """The pack is an org admin's: the registry is read for the bound caller with the org
    admin's cut (`platform=False`), never the registry view a platform admin's listing
    reads, whatever else the caller's token holds."""
    world = World().install(monkeypatch)
    world.registry = [{"name": "b1", "org": "acme"}]
    world.bots["b1"] = {"name": "b1", "namespace_roles": ["team=viewer"]}
    caller = principal(Role.ORG_ADMIN, Role.PLATFORM_ADMIN, org="acme")
    set_current_auth(caller)
    try:
        await section_pages("bots")
    finally:
        set_current_auth(None)
    assert world.bot_reads == [(caller, False)]


async def test_credentials_page_through_the_orgs_listing(monkeypatch) -> None:
    world = World().install(monkeypatch)
    world.serve(
        "credentials.list",
        "acme",
        None,
        {"credentials": [{"credential_id": "c1"}]},
        {"credentials": [{"credential_id": "c2"}]},
    )
    assert await section_pages("credentials") == [
        [{"credential_id": "c1"}],
        [{"credential_id": "c2"}],
    ]
    asked = [
        (args["scope"], args.get("cursor"), args["limit"])
        for name, _, _, args in world.calls
        if name == "credentials.list"
    ]
    # Each page as large as the listing answers, its input's bound.
    assert asked == [("org", None, 500), ("org", "1", 500)]
    # The estimate reads the first page alone.
    world.calls.clear()
    assert await sections.READERS["credentials"].estimate("acme", WINDOW) == 1 * 400
    assert [args.get("cursor") for _, _, _, args in world.calls] == [None]


async def test_governance_lists_sources_live_sources_trackers_then_holds(monkeypatch) -> None:
    world = World().install(monkeypatch)
    world.namespaces["acme"] = ["team"]
    _team_world(world)
    world.serve(
        "live.source.list",
        "acme",
        "team",
        {
            "sources": [
                {
                    "name": "metrics",
                    "engine": "clickhouse",
                    "host": None,
                    "tier": "production",
                    "tier_check": {
                        "state": "mismatch",
                        "tier": "production",
                        "deployment_tier": "staging",
                    },
                }
            ]
        },
    )
    world.serve(
        "tracker.source.list",
        "acme",
        None,
        {
            "sources": [
                {
                    "name": "issues",
                    "host": "tracker.example.com",
                    "namespaces": [{"namespace": "r1"}, {"namespace": "team"}],
                },
                {
                    "name": "hidden",
                    "host": "elsewhere.example.com",
                    "namespaces": [{"namespace": "r1"}],
                },
            ]
        },
    )
    [sources, holds] = await section_pages("governance")
    assert [(r.get("name"), r.get("upstream_host")) for r in sources] == [
        ("wiki", "api.notion.com"),
        ("metrics", None),
        ("issues", "tracker.example.com"),
    ]
    assert "upstream_host" not in sources[1]
    # A live source's tier check reaches the file as the listing serves it.
    assert (sources[1]["tier"], sources[1]["tier_check"]["state"]) == ("production", "mismatch")
    assert holds == [{"hold_id": "h1", "namespace": "team", "state": "active"}]
    asked = [args for name, _, ns, args in world.calls if name == "knowledge.legal_hold.list"]
    assert (asked[0]["include_released"], asked[0]["limit"]) == (True, 200)
    # The live listing is asked for the fields a row keeps, so it reads no operation,
    # breaker, rate or pending spec, in its one largest page.
    [live] = [args for name, _, _, args in world.calls if name == "live.source.list"]
    assert live["fields"] == [
        "name",
        "engine",
        "credential_mode",
        "host",
        "tier",
        "tier_check",
    ]
    assert live["limit"] == 1000
    # The estimate is a row a namespace in scope, and reads no listing.
    world.calls.clear()
    world.namespaces["acme"] = ["team", "alpha", "beta"]
    assert await sections.READERS["governance"].estimate("acme", WINDOW) == 3 * 1024
    assert world.calls == []


async def test_governance_keeps_whether_a_sources_counts_were_withheld(monkeypatch) -> None:
    """Fails when a source whose counts the listing withheld from the exporting admin
    reaches the file with its 0 and {} counts and no `counts_withheld`, which would read
    as real zeros, or when a hold row carries its own flag over no count."""
    world = World().install(monkeypatch)
    world.namespaces["acme"] = ["team"]
    _team_world(world)
    withheld = {
        "name": "calls",
        "kind": "recording",
        "retention_pending": 0,
        "excluded_items": {},
        "pending_changes": [{"id": "pc_1", "cause": "retention", "documents": None}],
        "counts_withheld": True,
    }
    world.serve("knowledge.source.list", "acme", "team", {"sources": [withheld]})
    world.serve(
        "knowledge.legal_hold.list",
        "acme",
        "team",
        {"holds": [{"hold_id": "h1", "namespace": "team", "counts_withheld": True}]},
    )
    [sources, holds] = await section_pages("governance")
    [row] = [r for r in sources if r.get("name") == "calls"]
    assert row["counts_withheld"] is True
    assert (row["retention_pending"], row["excluded_items"]) == (0, {})
    assert row["pending_changes"][0]["documents"] is None
    assert holds == [{"hold_id": "h1", "namespace": "team"}]


def test_one_live_listing_page_holds_every_live_source_a_namespace_may_hold() -> None:
    """`live.source.list` has no cursor, so governance reads one page of it a namespace:
    the setting that bounds a namespace's live sources cannot pass that page."""
    from server.settings import Settings
    from server.settings.catalog import upper_bound

    most = upper_bound(Settings, "live_sources_max_per_namespace")
    assert most <= sections.largest_page("live.source.list")


async def test_a_section_with_no_row_yields_a_page_and_no_row(monkeypatch) -> None:
    World().install(monkeypatch)
    for section in ("grants", "bots", "credentials", "governance"):
        pages = await section_pages(section)
        assert pages and [r for p in pages for r in p] == [], section
        assert await sections.READERS[section].estimate("acme", WINDOW) == 0


def _shaped(world: World, *, refused_rows: bool, idle: int = 0, other_org: bool = False) -> None:
    """Org acme with namespace team in scope; r1, which the gate refuses, holding rows or
    not; `idle` namespaces in scope with no row; and globex active or not."""
    world.namespaces["acme"] = ["team", *(f"idle-{i:04d}" for i in range(idle))]
    _team_world(world)
    if refused_rows:
        world.namespaces["acme"].append("r1")
        world.refused.add(("acme", "r1"))
        _team_world(world)  # the same reads answer r1's rows to a caller the gate admits
        world.serve(
            "grants.list",
            "acme",
            "r1",
            {"rows": [{"subject": "r1-member@example.com", "role": "admin"}]},
        )
        world.serve(
            "knowledge.source.list",
            "acme",
            "r1",
            {"sources": [{"name": "r1-wiki", "kind": "gdrive"}]},
        )
    if other_org:
        world.namespaces["globex"] = ["team"]
        _team_world(world, "globex")
        world.serve(
            "credentials.list", "globex", None, {"credentials": [{"credential_id": "globex-1"}]}
        )


def _undated(files: dict[str, bytes]) -> dict[str, Any]:
    """A pack's files less what differs between two exports of the same rows: the
    manifest's `created_at` and the signature over it."""
    manifest = {k: v for k, v in json.loads(files["manifest.json"]).items() if k != "created_at"}
    rest = {name: data for name, data in files.items() if not name.startswith("manifest.")}
    return {**rest, "manifest.json": manifest}


@pytest.mark.parametrize(
    "variant",
    [
        {"refused_rows": True},
        {"refused_rows": False, "idle": 1000},
        {"refused_rows": False, "other_org": True},
    ],
    ids=["refused-namespace-with-rows", "thousand-idle-namespaces", "second-org-active"],
)
async def test_rows_out_of_scope_leave_every_file_byte_identical(monkeypatch, variant) -> None:
    """A namespace the gate refuses, however many rows it holds,
    a thousand namespaces in scope with no rows, and a second org's activity each leave
    every file of the pack, the manifest included, the same bytes as without them; no
    refused name or id appears, and no file counts what was left out."""
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    plain = World().install(monkeypatch)
    _shaped(plain, refused_rows=False)
    expected = await pack_files()
    shaped = World().install(monkeypatch)
    _shaped(shaped, **variant)
    got = await pack_files()
    assert _undated(got) == _undated(expected)
    # The rows' files: the manifest's keys and signature are base64, which may hold any
    # two letters, and the manifest is compared whole above.
    rows = [data for name, data in got.items() if name.endswith(".jsonl")]
    assert not any(b"r1" in data or b"globex" in data for data in rows)
    assert not any(b"withheld" in data for data in rows)
    assert set(got) == {f"{s}.jsonl" for s in ACCESS} | {"manifest.json", "manifest.sig"}
