"""An add of an upstream another source already reads warns and stores the source with
its tenant and the reason both are kept; a namespace admin sets that reason alone; and
inspect answers it with the source's overlaps and, to a connected source's owner, its
covered items, while an observed source's counts, which come from its presenters' own
listings, go to a platform admin alone, as those of any source read per item. The registry
and its state are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth import authz
from server.core import request_work
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectOutput,
    KnowledgeSourceOverlap,
    KnowledgeSourceRegistration,
    KnowledgeSourceRotateInput,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceWarning,
)
from server.knowledge.app import mirrors, overlap, source_covering, source_passes
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.observability import degradations
from tests.unit.test_knowledge_sources import NS, ORG, SECRET, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = (ORG, NS, "design-decks")
TENANT = "notion:ws-1"
WARNING = KnowledgeSourceWarning(
    code="already_registered",
    message="this upstream is already registered as eng/wiki",
    registrations=[KnowledgeSourceRegistration(namespace="eng", name="wiki")],
)


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each add's tenant is TENANT, which another source already holds; the tenants the
    warning was asked about are recorded."""
    asked: list[str] = []

    async def added_tenant(kind: str, credential: str, config: dict[str, Any], **_: Any) -> str:
        return TENANT

    async def warning_for(org: str, tenant: str, **_: Any) -> KnowledgeSourceWarning | None:
        asked.append(tenant)
        return WARNING if tenant else None

    monkeypatch.setattr(app, "_added_tenant", added_tenant)
    monkeypatch.setattr(source_covering, "warning_for", warning_for)
    return asked


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value


def test_an_add_of_a_registered_upstream_warns_and_stores_its_tenant_and_reason(
    fake: _Store, registered: list[str]
) -> None:
    dry = asyncio.run(app.handle_knowledge_source_add(_add(dry_run=True)))
    assert dry.warnings == [WARNING] and KEY not in fake.rows
    out = asyncio.run(app.handle_knowledge_source_add(_add(duplicate_reason=" support only ")))
    assert out.warnings == [WARNING] and registered == [TENANT, TENANT]
    src = fake.rows[KEY]
    assert (src.tenant_key, src.duplicate_reason) == (TENANT, "support only")


def test_a_reason_is_at_most_its_bound_and_for_a_shared_credential_alone(
    fake: _Store, registered: list[str]
) -> None:
    with pytest.raises(InputError):
        _add(duplicate_reason="x" * (domain.DUPLICATE_REASON_CHARS + 1))
    with pytest.raises(InputError):
        _add(duplicate_reason="   ")  # stripped before its length is checked
    assert _update(duplicate_reason="  ").duplicate_reason == ""  # an update's clear
    e = _refused(
        app.handle_knowledge_source_add(
            _add(credential_mode="connected", credential="", duplicate_reason="why")
        )
    )
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "duplicate_reason"
    assert KEY not in fake.rows


def test_an_unanswered_tenant_leaves_the_add_unwarned_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an upstream that does not name its tenant leaves an add answering no
    warning with nothing in `degraded`: the caller reads that as no other registration,
    although none was checked."""

    async def tenant_id(kind: str, credential: Any, config: dict[str, Any]) -> str:
        raise RuntimeError("upstream down")

    async def added(kind: str, op: str) -> tuple[str, list[str]]:
        tenant = await app._added_tenant(kind, "secret", {}, op=op)
        return tenant, degradations.current()

    monkeypatch.setattr(source_covering, "tenant_id", tenant_id)
    tenant, notes = asyncio.run(added("notion", "knowledge.source.rotate"))
    assert tenant == "" and [n.partition(" (")[0] for n in notes] == [
        "knowledge.source.rotate: tenant_unread"
    ]
    assert asyncio.run(added("gdrive", "knowledge.source.add")) == ("", [])


def test_the_tenant_and_reason_round_trip_through_the_row_only_when_set() -> None:
    src = KnowledgeSource(ORG, NS, "wiki", "notion", "s1")
    assert json.loads(store._raw_columns(src)["options_json"]) == {}
    kept = dataclasses.replace(src, tenant_key=TENANT, duplicate_reason="support only")
    columns = store._raw_columns(kept)
    assert json.loads(columns["options_json"]) == {
        domain.TENANT_KEY: TENANT,
        domain.DUPLICATE_REASON: "support only",
    }
    row = {"org": ORG, "namespace": NS, "name": "wiki", "source_id": "s1", "active": 1, **columns}
    back = store._source(row)
    assert (back.tenant_key, back.duplicate_reason) == (TENANT, "support only")


def test_update_sets_and_clears_the_reason_alone(fake: _Store, registered: list[str]) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    asyncio.run(app.handle_knowledge_source_update(_update(duplicate_reason="a second path")))
    assert fake.rows[KEY].duplicate_reason == "a second path"
    written = fake.rows[KEY]
    asyncio.run(app.handle_knowledge_source_update(_update(duplicate_reason="a second path")))
    assert fake.rows[KEY] is written
    e = _refused(
        app.handle_knowledge_source_update(_update(duplicate_reason="x", mine_decisions=False))
    )
    assert e.extra["reason"] == "duplicate_reason_alone"
    asyncio.run(app.handle_knowledge_source_update(_update(duplicate_reason="")))
    assert fake.rows[KEY].duplicate_reason == ""
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], credential_mode="crawl")
    e = _refused(app.handle_knowledge_source_update(_update(duplicate_reason="why")))
    assert e.extra["reason"] == "duplicate_reason"


@pytest.mark.parametrize("tenant", ["notion:ws-2", ""], ids=["another workspace", "unanswered"])
def test_a_rotation_keeps_the_tenant_its_new_credential_reads(
    fake: _Store, registered: list[str], monkeypatch: pytest.MonkeyPatch, tenant: str
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.rows[KEY].tenant_key == TENANT
    new = SECRET.replace("a@b", "c@d")

    async def rotated_tenant(kind: str, credential: str, config: dict[str, Any], *, op: str) -> str:
        assert (credential, op) == (new, "knowledge.source.rotate")
        return tenant

    monkeypatch.setattr(app, "_added_tenant", rotated_tenant)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=new)
    asyncio.run(app.handle_knowledge_source_rotate(body))
    assert fake.rows[KEY].tenant_key == tenant


MIRROR = "acl-" + "e" * 24


@pytest.fixture
def mirror_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Each source's sync-state detail under its namespace's live mirror, MIRROR, which
    tests fill by source id; the reads of it are recorded under `reads`."""
    rows: dict[str, Any] = {"reads": []}

    async def live_mirror(org: str, namespace: str) -> str:
        return MIRROR

    async def read_states(org: str, ns: str, names: dict[str, str], **_: Any) -> Any:
        rows["reads"].append(ns)
        return {k: {"detail": json.dumps(rows[sid])} for k, sid in names.items() if sid in rows}

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(app.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(store, "read_states", read_states)
    return rows


def _platform_admin(monkeypatch: pytest.MonkeyPatch, admin: bool) -> None:
    monkeypatch.setattr(authz, "is_platform_admin", lambda _auth: admin)


def _inspected() -> KnowledgeSourceInspectOutput:
    return KnowledgeSourceInspectOutput.model_construct(
        covered=None, overlaps=None, duplicate_reason=""
    )


@pytest.mark.parametrize("connected", [False, True])
async def test_inspect_answers_the_reason_overlaps_and_covered_items(
    monkeypatch: pytest.MonkeyPatch, mirror_reads: dict[str, Any], connected: bool
) -> None:
    src = KnowledgeSource(
        ORG,
        NS,
        "wiki",
        "notion",
        "s1",
        access=domain.MIRRORED_ACCESS if connected else domain.NAMESPACE_ACCESS,
        credential_mode="connected" if connected else "shared",
        owner_subject="ada@example.com" if connected else "",
        duplicate_reason="" if connected else "support only",
    )
    counted = {overlap.OVERLAPS_KEY: {"s2": 4}, source_covering.COVERED_KEY: 12}
    mirror_reads["s1"] = counted

    async def shown(
        s: KnowledgeSource, detail: dict[str, Any], *, figures: bool
    ) -> list[KnowledgeSourceOverlap]:
        assert detail == counted and not figures
        return [KnowledgeSourceOverlap(namespace="eng", name="docs", items=4)]

    _platform_admin(monkeypatch, False)
    monkeypatch.setattr(overlap, "shown", shown)
    output = _inspected()
    side = source_passes.MirrorSide()
    await app._fill_overlaps(src, output, {} if connected else counted, side, details=True)
    assert output.overlaps == [KnowledgeSourceOverlap(namespace="eng", name="docs", items=4)]
    assert output.covered == (12 if connected else None)
    assert output.duplicate_reason == ("" if connected else "support only")
    # The owner of a connected source reads its own row under the mirror, once.
    assert mirror_reads["reads"] == ([MIRROR] if connected else [])
    hidden = _inspected()
    await app._fill_overlaps(src, hidden, counted, side, details=False)
    assert (hidden.covered, hidden.overlaps, hidden.duplicate_reason) == (None, None, "")


@pytest.mark.parametrize(
    ("kind", "detail"),
    [("notion", {}), ("gdrive", {source_covering.COVERED_KEY: 3})],
    ids=["not_counted_yet", "kind_that_never_covers"],
)
async def test_inspect_answers_no_covered_count_where_no_turn_counted_one(
    monkeypatch: pytest.MonkeyPatch,
    mirror_reads: dict[str, Any],
    kind: str,
    detail: dict[str, Any],
) -> None:
    src = KnowledgeSource(
        ORG,
        NS,
        "mine",
        kind,
        "s1",
        access=domain.MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject="ada@example.com",
    )
    mirror_reads["s1"] = detail
    _platform_admin(monkeypatch, False)
    output = _inspected()
    await app._fill_overlaps(src, output, {}, source_passes.MirrorSide(), details=True)
    assert output.covered is None
    # A kind that never covers sends no read for counts it never answers.
    assert mirror_reads["reads"] == ([MIRROR] if kind == "notion" else [])


async def test_a_shared_per_item_source_s_overlaps_go_to_a_platform_admin_alone(
    monkeypatch: pytest.MonkeyPatch, mirror_reads: dict[str, Any]
) -> None:
    """Fails when a reader of the namespace is shown the overlaps of a chat source whose
    private channels are read for their members, counts of copies only some readers may
    read, or when a platform admin's are not read from the request's one mirror read."""
    channels = KnowledgeSource(
        ORG,
        NS,
        "channels",
        "slack",
        "s1",
        config={"team_id": "T1"},
        access=domain.MIRRORED_ACCESS,
        tenant_key="slack:T1",
    )
    other = KnowledgeSource(ORG, "eng", "general", "slack", "s2", tenant_key="slack:T1")

    async def latest_by_id(org: str, ids: list[str]) -> list[KnowledgeSource]:
        return [s for s in (channels, other) if s.source_id in ids]

    async def readable(org: str, namespaces: list[str], *, unverified: str) -> list[str]:
        return namespaces

    monkeypatch.setattr(store, "latest_by_id", latest_by_id)
    monkeypatch.setattr(authz, "readable_among", readable)
    side = source_passes.MirrorSide(MIRROR, {"s1": {overlap.OVERLAPS_KEY: {"s2": 5}}})
    _platform_admin(monkeypatch, False)
    viewer = _inspected()
    await app._fill_overlaps(channels, viewer, {}, side, details=True)
    assert viewer.overlaps is None
    _platform_admin(monkeypatch, True)
    admin = _inspected()
    await app._fill_overlaps(channels, admin, {}, side, details=True)
    assert admin.overlaps == [KnowledgeSourceOverlap(namespace="eng", name="general", items=5)]
    assert mirror_reads["reads"] == []  # the request's one read, which `side` holds


@pytest.mark.parametrize("admin", [False, True])
async def test_inspect_answers_an_observed_source_s_counts_to_a_platform_admin_alone(
    monkeypatch: pytest.MonkeyPatch, mirror_reads: dict[str, Any], admin: bool
) -> None:
    """Fails when a reader of the namespace is shown the counts of an observed source,
    which come from its presenters' own listings, or when a platform admin's are not read
    from the source's own row in the request's one mirror read."""
    src = KnowledgeSource(
        ORG,
        NS,
        "wiki",
        "notion",
        "s1",
        access=domain.OBSERVED_ACCESS,
        credential_mode="shared",
        duplicate_reason="support only",
    )
    counted = {overlap.OVERLAPS_KEY: {"s2": 4}, source_covering.COVERED_KEY: 7}

    async def shown(
        s: KnowledgeSource, detail: dict[str, Any], *, figures: bool
    ) -> list[KnowledgeSourceOverlap]:
        assert detail == counted and figures
        return [KnowledgeSourceOverlap(namespace="eng", name="docs", items=4)]

    monkeypatch.setattr(overlap, "shown", shown)
    _platform_admin(monkeypatch, admin)
    output = _inspected()
    # Every reader of a shared source is shown its details, so the namespace row's state
    # is handed in; the counts are read from the source's own row under the mirror.
    side = source_passes.MirrorSide(MIRROR, {"s1": counted})
    await app._fill_overlaps(src, output, {}, side, details=True)
    assert output.duplicate_reason == "support only"
    if admin:
        assert output.covered == 7
        assert output.overlaps == [KnowledgeSourceOverlap(namespace="eng", name="docs", items=4)]
    else:
        assert (output.covered, output.overlaps) == (None, None)
    assert mirror_reads["reads"] == []  # the request's one read, which `side` holds


# ---- the CLI ----


def test_the_cli_prints_the_warning_and_sends_the_reason(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.knowledge_source_cli import answer_every_call, run_source

    key = tmp_path / "token.txt"
    key.write_text("secret", encoding="utf-8")
    answer = {"name": "wiki", "warnings": [WARNING.model_dump(mode="json")]}
    sent = answer_every_call(monkeypatch, 200, answer)
    add = ["add", "--namespace", "docs", "--org", "acme", "--name", "wiki", "--kind", "notion"]
    add += ["--item", "workspace", "--credential-file", str(key)]
    assert run_source([*add, "--duplicate-reason", "support only"]) == 0
    assert sent[-1]["duplicate_reason"] == "support only"
    err = capsys.readouterr().err.splitlines()
    assert f"WARNING already_registered: {WARNING.message}" in err
    assert any("--duplicate-reason" in line for line in err)
    assert run_source(add) == 0 and "duplicate_reason" not in sent[-1]


def test_the_cli_sends_the_reason_alone_on_update(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.knowledge_source_cli import answer_every_call, run_source

    sent = answer_every_call(monkeypatch, 200, {"name": "wiki"})
    update = ["update", "--namespace", "docs", "--org", "acme", "--name", "wiki"]
    assert run_source([*update, "--duplicate-reason", ""]) == 0
    assert sent == [
        {
            "op": "knowledge.source.update",
            "org": "acme",
            "namespace": "docs",
            "name": "wiki",
            "duplicate_reason": "",
        }
    ]
    assert run_source([*update, "--duplicate-reason", "x", "--pause"]) == 2
    assert run_source([*update, "--duplicate-reason", "x", "--recheck-after-s", "60"]) == 2
    assert len(sent) == 1
    assert "--duplicate-reason is given alone" in capsys.readouterr().err


def test_inspect_prints_covered_and_each_overlap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.knowledge.domain.sources import HIDDEN_REGISTRATION
    from tests.unit.knowledge_source_cli import answer_every_call, run_source

    answer = KnowledgeSourceInspectOutput(
        name="pages",
        kind="notion",
        covered=12,
        duplicate_reason="support only",
        overlaps=[
            KnowledgeSourceOverlap(namespace="eng", name="wiki", items=9),
            KnowledgeSourceOverlap(items=2),
        ],
    ).model_dump(mode="json")
    answer_every_call(monkeypatch, 200, answer)
    assert run_source(["inspect", "--namespace", "docs", "--org", "acme", "--name", "pages"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert "covered: 12" in out and "duplicate_reason: support only" in out
    at = out.index("overlaps: 2")
    assert out[at + 1 : at + 3] == ["  eng/wiki\t9 items", f"  {HIDDEN_REGISTRATION}\t2 items"]


# ---- connected accounts ----


async def test_connection_list_sums_each_provider_s_covered_items_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import connections, mirrors

    def mine(namespace: str, kind: str, sid: str, **kw: Any) -> KnowledgeSource:
        return KnowledgeSource(
            ORG,
            namespace,
            sid,
            kind,
            sid,
            access=domain.MIRRORED_ACCESS,
            credential_mode="connected",
            owner_subject="ada@example.com",
            **kw,
        )

    owned = [
        mine("a", "notion", "n1"),
        mine("b", "notion", "n2"),
        mine("b", "linear", "l1"),
        mine("a", "notion", "gone", active=False),
        mine("a", "gdrive", "g1"),
    ]
    covered = {"n1": 5, "n2": 1, "l1": 2, "gone": 40, "g1": 30}
    asked: list[Any] = []

    async def connected_sources(org: str, subject: str) -> list[KnowledgeSource]:
        assert (org, subject) == (ORG, "ada@example.com")
        return owned

    async def mirrors_of(org: str, namespaces: list[str], **_: Any) -> dict[str, str]:
        # Namespace b has two live mirrors: its turns write under the first by name.
        return {f"acl-{ns}": ns for ns in namespaces} | {"acl-z": "b"}

    async def read_states_of(org: str, keys: dict[Any, str]) -> dict[Any, dict[str, str]]:
        asked.append(sorted(keys))
        return {
            k: {"detail": json.dumps({source_covering.COVERED_KEY: covered[k[1]]})} for k in keys
        }

    monkeypatch.setattr(store, "connected_sources", connected_sources)
    monkeypatch.setattr(mirrors, "mirrors_of", mirrors_of)
    monkeypatch.setattr(store, "read_states_of", read_states_of)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        assert await connections._covered(ORG, "ada@example.com") == {"notion": 6, "linear": 2}
    assert asked == [[("acl-a", "n1"), ("acl-b", "l1"), ("acl-b", "n2")]]
    assert bag.mirror_marked  # the answer carries a figure read from the mirrors
    with request_work.bind(None):
        assert await connections._covered(ORG, "ada@example.com") == {}
    assert len(asked) == 1  # an unbound direct call reads no mirror

    async def down(org: str, subject: str) -> list[KnowledgeSource]:
        raise RuntimeError("store down")

    monkeypatch.setattr(store, "connected_sources", down)
    assert await connections._covered(ORG, "ada@example.com") == {}
