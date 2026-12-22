"""A source's recheck age: a namespace admin sets `recheck_after_s` on a source whose
copies are read per item, and every read path asks the source live before serving a copy
whose list is older, all at once; a copy the source denies is left out uncounted, and one
it gives no answer for is withheld and counted `recheck_unavailable`. The age is stored in
the row's options, set alone, at most the list bound, and only once every live process
keeps it. The registry, the mirror, the clock and the source's live answers are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.context import current_auth
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.errors import LoomServerError
from server.core.fresh import Fresh, FreshUnavailable
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import coverage_tally, permission_recheck, read_item
from server.knowledge.app import source_access as plan_app
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.knowledge.store.documents import PageDocument
from server.live.app import fresh
from server.settings import settings
from tests.unit import test_assigned_source as assigned
from tests.unit.principals import acting_as, principal
from tests.unit.test_cli_knowledge_source import UPDATE, _answers, _run
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = (ORG, NS, "design-decks")
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
MIRROR = "acl-0123456789abcdef01234567"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
ANN = ReaderIdentity("user:ann", frozenset({"ann@example.com"}), frozenset({"example.com"}))


# ---- the age in the row ----


def _row(src: KnowledgeSource, columns: dict[str, str]) -> dict[str, Any]:
    return {
        "org": src.org,
        "namespace": src.namespace,
        "name": src.name,
        "source_id": src.source_id,
        "credential_mode": src.credential_mode,
        "access": src.access,
        "active": 1,
        **columns,
    }


def test_a_native_row_holds_the_age_only_when_set_and_reads_it_back() -> None:
    src = KnowledgeSource(
        org=ORG, namespace=NS, name="drive", kind="gdrive", source_id="s1", access="mirrored"
    )
    off = store._raw_columns(src)
    assert json.loads(off["options_json"]) == {}
    on = dataclasses.replace(src, recheck_after_s=900, discover_org_wide=True)
    columns = store._raw_columns(on)
    assert json.loads(columns["options_json"]) == {
        "discover_org_wide": True,
        "recheck_after_s": 900,
    }
    assert store._source(_row(on, columns)).recheck_after_s == 900
    assert store._source(_row(src, off)).recheck_after_s == 0


def test_a_crawl_rows_selectors_read_the_same_beside_the_age() -> None:
    """Fails when the age changes the selectors a crawl reads (its approval's scope)."""
    selectors = {
        "directory_subject": "admin@example.com",
        "subjects": [{"type": "person", "email": "ann@example.com"}],
    }
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id="s2",
        access="mirrored",
        credential_mode="crawl",
        crawl_options=selectors,
        recheck_after_s=600,
    )
    columns = store._raw_columns(src)
    assert json.loads(columns["options_json"]) == {**selectors, "recheck_after_s": 600}
    read = store._source(_row(src, columns))
    assert read.recheck_after_s == 600 and read.crawl_options == selectors


@pytest.mark.parametrize(
    ("stored", "age"),
    [({"recheck_after_s": 60}, 60), ({}, 0), ({"recheck_after_s": True}, 0)]
    + [({"recheck_after_s": v}, 0) for v in ("60", 60.0, -5, 0, None)],
)
def test_only_a_positive_whole_number_is_an_age(stored: dict[str, Any], age: int) -> None:
    assert domain.recheck_after(stored) == age


def test_the_gate_constant_names_its_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_source_recheck_age_gate.sql")]
    assert names == [f"{domain.RECHECK_AGE_MIGRATION:03d}_source_recheck_age_gate.sql"]


# ---- knowledge.source.update ----


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Whether every live process keeps the age; each read is recorded."""
    state: dict[str, Any] = {"ready": True, "asked": []}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["ready"]) or migration != domain.RECHECK_AGE_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    return state


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value


def _mirrored(fake: _Store, **kw: Any) -> KnowledgeSource:
    """A shared folder-store source whose copies the sync writes into the mirror."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], access=domain.MIRRORED_ACCESS, **kw)
    return fake.rows[KEY]


def test_update_sets_and_clears_it_and_the_same_value_writes_nothing(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    held = _mirrored(fake)
    asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=900)))
    assert fake.rows[KEY].recheck_after_s == 900
    assert fleet["asked"] == [domain.RECHECK_AGE_MIGRATION]
    written = fake.rows[KEY]
    asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=900)))
    assert fake.rows[KEY] is written
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert seen.access_rule is not None and seen.access_rule.recheck_after_s == 900
    asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=0)))
    # Every other field of the source stays as it was.
    assert dataclasses.replace(fake.rows[KEY], version=held.version) == dataclasses.replace(
        held, version=held.version
    )


def test_an_age_above_the_list_bound_is_refused_naming_it(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    _mirrored(fake)
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=3601)))
    assert (e.status_code, e.to_detail()["code"]) == (422, "VALIDATION_FAILED")
    assert e.extra["reason"] == "recheck_above_bound"
    assert "3600 seconds" in str(e) and "knowledge_source_acl_stale_seconds" in str(e)
    asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=3600)))
    assert fake.rows[KEY].recheck_after_s == 3600


def test_storing_an_age_waits_for_every_process_and_turning_it_off_does_not(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    """Fails when a build that drops the key could rewrite a row that holds it, or when
    turning the age off waits on the rollout."""
    _mirrored(fake, recheck_after_s=600)
    fleet["ready"] = False
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=900)))
    assert (e.status_code, e.to_detail()["code"]) == (503, "OVERLOADED")
    assert e.extra["reason"] == "rollout_incomplete"
    assert fake.rows[KEY].recheck_after_s == 600
    asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=0)))
    assert fake.rows[KEY].recheck_after_s == 0


def test_a_source_not_read_per_item_takes_none(fake: _Store, fleet: dict[str, Any]) -> None:
    """A namespace-wide source and one assigned to a worker are refused naming why, and a
    source worker's own registration as its owner's."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60)))
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "recheck_after_s"
    fake.rows[KEY] = dataclasses.replace(
        assigned._row(), namespace=NS, name="design-decks", access=domain.MIRRORED_ACCESS
    )
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60)))
    assert e.to_detail()["code"] == "BAD_CONFIG" and "permission_lag_bound_s" in str(e)
    fake.rows[KEY] = dataclasses.replace(
        fake.rows[KEY], worker_subject="", access=domain.MIRRORED_ACCESS
    )
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60)))
    assert e.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert fleet["asked"] == []


def test_it_is_set_alone_by_a_namespace_admin(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _mirrored(fake)
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60, include=["pdf"])))
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "recheck_alone"

    async def no(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(app.authz, "row_in_scope", no)
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60)))
    assert (e.status_code, e.to_detail()["code"]) == (403, "AUTH_INSUFFICIENT")
    assert str(e.to_detail()["message"]).startswith("recheck_after_s is set by a namespace")
    assert fake.rows[KEY].recheck_after_s == 0 and fleet["asked"] == []


def test_the_audit_row_names_it_when_sent(fake: _Store, fleet: dict[str, Any]) -> None:
    _mirrored(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=900)))
    answer = out.model_dump()
    assert (
        app.source_update_audit_subject(_update(recheck_after_s=900), answer)["recheck_after_s"]
        == 900
    )
    assert "recheck_after_s" not in app.source_update_audit_subject(_update(), answer)


def test_the_cli_sends_the_age_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _answers(monkeypatch, 200, {"name": "handbook"})
    assert _run([*UPDATE, "--recheck-after-s", "900"]) == 0
    assert sent == [
        {
            "op": "knowledge.source.update",
            "org": "acme",
            "namespace": "docs",
            "name": "handbook",
            "recheck_after_s": 900,
        }
    ]
    assert _run([*UPDATE, "--recheck-after-s", "900", "--include", "pdf"]) == 2
    assert _run([*UPDATE, "--recheck-after-s", "900", "--pause"]) == 2
    assert len(sent) == 1
    with pytest.raises(SystemExit):
        _run([*UPDATE, "--recheck-after-s", "-1"])


# ---- the reads ----


def _uri(n: int) -> str:
    return f"gdrive:file-{n}#{SOURCE_ID}"


def _page_row(uri: str, kind: str = "gdrive", name: str = "drive") -> PageDocument:
    return PageDocument(
        namespace=MIRROR,
        source_uri=uri,
        title="",
        source_link="",
        source_modified_at="",
        actor=domain.SYNC_WORKER_ACTOR,
        metadata=json.dumps({"source_kind": kind, "source_name": name}),
        version=1,
        content_sha256="",
        tags=[f"source-id:{SOURCE_ID}"],
        format="",
        source_class="",
        protected_by="",
        revision=0,
        hidden_json="",
        hidden_visible=(),
    )


class _Mirror:
    """One mirrored source of the collection, its listing started `listed` ago, with a
    recheck age of `age` seconds, and its copies' rows; every read is recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.age = 600
        self.listed = timedelta(minutes=20)
        self.access = AccessList(emails=("ann@example.com",))
        self.page_reads: list[list[tuple[str, str]]] = []
        self.kind = "gdrive"
        monkeypatch.setattr(plan_app, "now", lambda: NOW)
        monkeypatch.setattr(plan_app.pg, "enabled", lambda: False)
        monkeypatch.setattr(plan_app.store, "active_sources", self.active_sources)
        monkeypatch.setattr(plan_app.store, "listings", self.listings)
        monkeypatch.setattr(plan_app.store, "metadata", self.metadata)
        monkeypatch.setattr(plan_app.store, "group_members", self.no_groups)
        monkeypatch.setattr(plan_app.mirrors_repo, "mirrors_of", self.mirrors)
        monkeypatch.setattr(plan_app.documents, "page_documents", self.page_documents)
        monkeypatch.setattr(plan_app, "resolve_reader", self.resolve_reader)
        monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)

    def row(self) -> dict[str, Any]:
        return {
            "namespace": NS,
            "name": "drive",
            "credential_mode": "shared",
            "source_id": SOURCE_ID,
            "owner_subject": "",
            "worker_subject": "",
            "discover_org_wide": False,
            "recheck_after_s": self.age,
        }

    async def active_sources(self, org: str, namespaces: list[str], **_: Any) -> list[Any]:
        return [self.row()]

    async def listings(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        started = NOW - self.listed
        return [{"namespace": MIRROR, "source_id": SOURCE_ID, "started_at": started}]

    async def metadata(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [
            {
                "org": ORG,
                "namespace": ns,
                "source_uri": uri,
                "tags": [f"source-id:{SOURCE_ID}"],
                "version": 1,
                "revision": 0,
                "superseded_at": None,
                "access_json": to_json(self.access),
            }
            for ns, uri in pairs
        ]

    async def no_groups(self, org: str, wanted: list[Any]) -> list[dict[str, Any]]:
        return []

    async def mirrors(self, org: str, namespaces: list[str], **_: Any) -> dict[str, str]:
        return {MIRROR: NS}

    async def page_documents(self, org: str, addresses: list[tuple[str, str]]) -> list[Any]:
        self.page_reads.append(sorted(addresses))
        return [_page_row(uri, self.kind) for _, uri in addresses]

    async def resolve_reader(self, org: str, subject: str, **_: Any) -> ReaderIdentity:
        return ANN


@dataclasses.dataclass
class _Upstream:
    """`fresh.item_of` and `fresh.verify` as recorders: each address asked, and the answer
    for an address (the source admits it unless told otherwise)."""

    answers: dict[str, Fresh | FreshUnavailable] = dataclasses.field(default_factory=dict)
    verified: list[str] = dataclasses.field(default_factory=list)
    audience: str = ""

    def item_of(self, org: str, namespace: str, row: Any, range: Any) -> Any:
        assert (org, namespace, range) == (ORG, NS, None)
        return SimpleNamespace(
            source_uri=row["source_uri"], mirrored=True, copy_namespace=row["namespace"]
        )

    async def verify(
        self, item: Any, reach: Any, *, deadline: float, audit_namespace: str
    ) -> Fresh | FreshUnavailable:
        self.verified.append(item.source_uri)
        assert audit_namespace == MIRROR
        return self.answers.get(item.source_uri, _fresh())


def _fresh(state: str = "present") -> Fresh:
    return Fresh(read_at=NOW, changed=False, state=state)  # type: ignore[arg-type]


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> _Mirror:
    return _Mirror(monkeypatch)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> _Upstream:
    fake = _Upstream()
    monkeypatch.setattr(permission_recheck.fresh, "item_of", fake.item_of)
    monkeypatch.setattr(permission_recheck.fresh, "verify", fake.verify)
    monkeypatch.setattr(
        permission_recheck.broker,
        "request_reach",
        lambda auth: SimpleNamespace(reader=ANN.subject, audience=fake.audience),
    )
    return fake


@pytest.fixture
def reader() -> Iterator[None]:
    with acting_as(principal("viewer", namespaces=(NS,), subject=ANN.subject)):
        yield


def _candidate(n: int) -> dict[str, Any]:
    return {"namespace": MIRROR, "source_uri": _uri(n), "revision": 0, "doc_version": 1}


async def _plan() -> plan_app.ReadPlan:
    plan = plan_app.ReadPlan(ORG)
    plan._auth = current_auth()
    plan._reader_subject = ANN.subject
    await plan_app._prepare(plan, await plan_app.store.active_sources(ORG, [NS]), ANN.subject)
    plan._bindings = tuple(sorted((m, s, o) for (m, s), o in plan.sources.items()))
    return plan


def _served(*batches: list[int]) -> tuple[list[list[str]], dict[str, int]]:
    """The addresses `check` admits of each batch, from one plan in one request, and what
    the request counted withheld."""

    async def run() -> list[list[str]]:
        plan = await _plan()
        return [
            [a.candidate["source_uri"] for a in await plan.check([_candidate(n) for n in b])]
            for b in batches
        ]

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect() as tally:
        served = asyncio.run(run())
    return served, {k: v for k, v in tally.counts().items()}


def test_the_plan_binds_each_sources_age(mirror: _Mirror, reader: None) -> None:
    plan = asyncio.run(_plan())
    assert plan.recheck_ages == {(MIRROR, SOURCE_ID): 600}
    mirror.age = 0
    assert asyncio.run(_plan()).recheck_ages == {}


def test_a_copy_within_the_age_is_served_and_its_source_not_asked(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    mirror.listed = timedelta(minutes=5)
    assert _served([1, 2]) == ([[_uri(1), _uri(2)]], {})
    assert upstream.verified == [] and mirror.page_reads == []
    # Off, a copy past any age is served as before.
    mirror.listed, mirror.age = timedelta(minutes=50), 0
    assert _served([1]) == ([[_uri(1)]], {})
    assert upstream.verified == []


def test_every_copy_past_the_age_is_asked_at_once_with_the_reads_deadline(
    mirror: _Mirror, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the recheck is called with another signature than the shared one, with
    targets other than (the collection the caller named, the copy's row), for another
    caller, or under another deadline."""
    calls: list[tuple[Any, ...]] = []

    async def recheck(
        org: str, targets: Any, *, auth: Any, deadline: float
    ) -> list[permission_recheck.RecheckOutcome]:
        calls.append((org, [(ns, row["source_uri"]) for ns, row in targets], auth, deadline))
        return ["admits"] * len(targets)

    monkeypatch.setattr(permission_recheck, "recheck", recheck)
    monkeypatch.setattr(permission_recheck, "deadline", lambda: 1234.5)
    assert _served([1, 2]) == ([[_uri(1), _uri(2)]], {})
    assert calls == [(ORG, [(NS, _uri(1)), (NS, _uri(2))], calls[0][2], 1234.5)]
    assert calls[0][2] is not None and calls[0][2].subject == ANN.subject
    assert mirror.page_reads == [[(MIRROR, _uri(1)), (MIRROR, _uri(2))]]


def test_a_denied_copy_is_dropped_uncounted_and_asked_once_a_request(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    upstream.answers[_uri(2)] = _fresh("no_access")
    served, withheld = _served([1, 2], [2, 3])
    assert served == [[_uri(1)], [_uri(3)]] and withheld == {}
    assert upstream.verified == [_uri(1), _uri(2), _uri(3)]


@pytest.mark.parametrize(
    "reason", ["no_binding", "rate_limited", "deadline", "unavailable", "not_permitted"]
)
def test_a_copy_without_an_answer_is_withheld_and_counted(
    mirror: _Mirror, upstream: _Upstream, reader: None, reason: str
) -> None:
    upstream.answers[_uri(1)] = FreshUnavailable(reason=reason)  # type: ignore[arg-type]
    assert _served([1, 2]) == ([[_uri(2)]], {"recheck_unavailable": 1})


def test_a_copy_whose_row_is_gone_is_withheld_and_never_asked(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(org: str, addresses: list[tuple[str, str]]) -> list[Any]:
        return []

    monkeypatch.setattr(plan_app.documents, "page_documents", none)
    assert _served([1]) == ([[]], {"recheck_unavailable": 1})
    assert upstream.verified == []


def test_under_a_bound_audience_a_copy_past_the_age_is_withheld_unasked(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    """The audience's admission checked every member; a live re-read checks one reader,
    so it answers nothing for an audience and the copy is withheld."""
    upstream.audience = "group:eng"
    assert _served([1, 2]) == ([[]], {"recheck_unavailable": 2})
    assert upstream.verified == []


# ---- a connected source: only its owner's session reads it live ----

OWNER = "user:ann"


def _connected() -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="pages",
        kind="notion",
        source_id=SOURCE_ID,
        access=domain.MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject=OWNER,
        recheck_after_s=600,
    )


def _held_plan() -> plan_app.ReadPlan:
    """A plan bound to the connected source's mirror, its listing past the age."""
    plan = plan_app.ReadPlan(ORG)
    plan._auth = current_auth()
    plan.sources = {(MIRROR, SOURCE_ID): NS}
    plan.listing_starts = {(MIRROR, SOURCE_ID): NOW - timedelta(minutes=20)}
    plan.recheck_ages = {(MIRROR, SOURCE_ID): 600}
    return plan


def _copy(uri: str) -> plan_app.Admitted:
    document = {"namespace": MIRROR, "source_uri": uri, "tags": [f"source-id:{SOURCE_ID}"]}
    access = AccessList(owner=OWNER, emails=("ann@example.com", "bob@example.com"))
    return plan_app.Admitted(NS, {"namespace": MIRROR, "source_uri": uri}, document, access)


@pytest.mark.parametrize(("subject", "served"), [(OWNER, True), ("user:bob", False)])
def test_a_connected_sources_copy_past_the_age_reaches_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, subject: str, served: bool
) -> None:
    """The live re-read refuses every reader but the account's owner before any upstream
    call, so past the age a non-owner's copy is withheld and counted, and the owner's is
    served once the source admits it."""
    from server.knowledge.app import connected_accounts

    reread: list[str] = []

    async def source(org: str, namespace: str, name: str) -> KnowledgeSource:
        return _connected()

    async def own_subject(auth: Any) -> tuple[str, str]:
        return ORG, auth.subject

    async def rereads(item: Any, *_: Any) -> Fresh:
        reread.append(item.source_uri)
        return _fresh()

    async def admits(namespace: str) -> bool:
        return True

    monkeypatch.setattr(plan_app, "now", lambda: NOW)
    monkeypatch.setattr(read_item, "source", source)
    monkeypatch.setattr(connected_accounts, "own_subject", own_subject)
    monkeypatch.setattr(fresh, "_reread", rereads)
    monkeypatch.setattr(
        permission_recheck.broker,
        "request_reach",
        lambda auth: SimpleNamespace(
            org=ORG, reader=auth.subject, audience="", unreadable=False, admits=admits
        ),
    )

    async def page_documents(org: str, addresses: list[tuple[str, str]]) -> list[Any]:
        return [_page_row(uri, "notion", "pages") for _, uri in addresses]

    monkeypatch.setattr(plan_app.documents, "page_documents", page_documents)
    copy = _copy(f"notion:page-1#{SOURCE_ID}")
    with (
        acting_as(principal("viewer", namespaces=(NS,), subject=subject)),
        request_work.bind(request_work.RequestWork()),
        coverage_tally.collect() as tally,
    ):
        kept = asyncio.run(_held_plan()._rechecked([copy]))
    assert kept == ([copy] if served else [])
    assert tally.counts() == ({} if served else {"recheck_unavailable": 1})
    assert reread == ([copy.candidate["source_uri"]] if served else [])
