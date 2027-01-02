"""A source's recheck age: a namespace admin sets `recheck_after_s` on a shared or
connected source whose copies are read per item, and every read path asks the source live
before serving a copy whose list is older, in one call; a copy the source denies is left
out uncounted, and one it gives no answer for is withheld and counted
`recheck_unavailable`, unread and unasked when no source can answer for it. A plan's asks
wait at most the live timeout together. A read asks about the copies it keeps once its
mirror stream is closed and outside the plan's lock, search and listing only about copies
they may show; an item two sources hold is served from the other copy when the source of
the one a read would serve drops it, as a fetch serves it. A listing gives a copy no
source can answer for no place on its page, asks about the copies an item would serve
before the one it places, and reads again for the copies its page lost. The age is stored
in a native row's options, set alone, at most the list bound, and only once every live
process keeps it. The registry, the mirror, its streams, the clock and the source's live
answers are fakes."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth import reach as auth_reach
from server.auth.context import current_auth
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.datetimes import to_naive_utc_second
from server.core.errors import LoomServerError
from server.core.fresh import Fresh, FreshUnavailable
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    coverage_tally,
    document_reads,
    permission_recheck,
    read_item,
    source_documents,
    source_listing,
    source_search,
)
from server.knowledge.app import source_access as plan_app
from server.knowledge.app import sources as app
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_list_proofs import ListProofs
from server.knowledge.domain import list_order
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.list_order import Position
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as stored_documents
from server.knowledge.store import sources as store
from server.knowledge.store.documents import DocumentRow, PageDocument
from server.live.app import fresh
from server.live.app.broker import request_reach
from server.observability import genai
from server.settings import settings
from tests.unit import test_assigned_source as assigned
from tests.unit.knowledge_source_cli import answer_every_call, run_source
from tests.unit.principals import acting_as, principal
from tests.unit.test_cli_knowledge_source import UPDATE
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = (ORG, NS, "design-decks")
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
MIRROR = "acl-0123456789abcdef01234567"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# A second source of the mirror, which sets no recheck age.
OTHER_ID = "66666666-7777-4888-8999-aaaaaaaaaaaa"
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


def test_a_crawl_rows_options_hold_its_selectors_alone() -> None:
    """Fails when an age reaches a crawl row's strictly parsed options, which a build that
    does not know the key reads as no selectors."""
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
    assert json.loads(columns["options_json"]) == selectors
    read = store._source(_row(src, columns))
    assert read.recheck_after_s == 0 and read.crawl_options == selectors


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


def _inspected() -> Any:
    """The source's access rule, as inspect answers it."""
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert seen.access_rule is not None
    return seen.access_rule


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
    assert _inspected().recheck_after_s == 900
    asyncio.run(app.handle_knowledge_source_update(_update(recheck_after_s=0)))
    assert _inspected().recheck_after_s == 0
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
    """A namespace-wide source, a crawl, whose copies are never re-read live, and one
    assigned to a worker are refused naming why, and a source worker's own registration
    as its owner's."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    # Offered no age: the dashboard shows the field only where one is answered.
    assert _inspected().recheck_after_s is None
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60)))
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "recheck_after_s"
    held = fake.rows[KEY]
    fake.rows[KEY] = dataclasses.replace(
        held, access=domain.MIRRORED_ACCESS, credential_mode="crawl"
    )
    e = _refused(app.handle_knowledge_source_update(_update(recheck_after_s=60)))
    assert e.to_detail()["code"] == "BAD_CONFIG" and "crawl" in str(e)
    assert fake.rows[KEY].recheck_after_s == 0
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
    sent = answer_every_call(monkeypatch, 200, {"name": "handbook"})
    assert run_source([*UPDATE, "--recheck-after-s", "900"]) == 0
    assert sent == [
        {
            "op": "knowledge.source.update",
            "org": "acme",
            "namespace": "docs",
            "name": "handbook",
            "recheck_after_s": 900,
        }
    ]
    assert run_source([*UPDATE, "--recheck-after-s", "900", "--include", "pdf"]) == 2
    assert run_source([*UPDATE, "--recheck-after-s", "900", "--pause"]) == 2
    assert len(sent) == 1
    with pytest.raises(SystemExit):
        run_source([*UPDATE, "--recheck-after-s", "-1"])


# ---- the reads ----


def _uri(n: int, source: str = SOURCE_ID) -> str:
    return f"gdrive:file-{n}#{source}"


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
    recheck age of `age` seconds, and its copies' rows; every read is recorded. With
    `other`, a second source of the same mirror, with an age of `other_age`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.age = 600
        self.listed = timedelta(minutes=20)
        self.access = AccessList(emails=("ann@example.com",))
        # A copy's own list, by its address, in place of `access`.
        self.lists: dict[str, AccessList] = {}
        self.page_reads: list[list[tuple[str, str]]] = []
        self.kind = "gdrive"
        self.other = False
        self.other_age = 0
        # When a copy was written, by its address, in place of NOW.
        self.written: dict[str, datetime] = {}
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
            "kind": "",
            "source_kind": self.kind,
            "discover_org_wide": False,
            "recheck_after_s": self.age,
        }

    async def active_sources(self, org: str, namespaces: list[str], **_: Any) -> list[Any]:
        other = {
            **self.row(),
            "name": "folder",
            "source_id": OTHER_ID,
            "recheck_after_s": self.other_age,
        }
        return [self.row(), other] if self.other else [self.row()]

    async def listings(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        started = NOW - self.listed
        return [{"namespace": m, "source_id": s, "started_at": started} for m, s in pairs]

    async def metadata(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [
            {
                "org": ORG,
                "namespace": ns,
                "source_uri": uri,
                "tags": [f"source-id:{uri.rpartition('#')[2]}"],
                "version": 1,
                "revision": 0,
                "superseded_at": None,
                "ingested_at": self.written.get(uri, NOW),
                "dated_at": None,
                "access_json": to_json(self.lists.get(uri, self.access)),
            }
            for ns, uri in pairs
        ]

    async def no_groups(
        self, org: str, wanted: list[Any], emails: frozenset[str]
    ) -> list[dict[str, Any]]:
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
    deadlines: list[float] = dataclasses.field(default_factory=list)
    audience: str = ""
    # What `probe` read at each ask, when a test sets one.
    probe: Callable[[], Any] | None = None
    seen: list[Any] = dataclasses.field(default_factory=list)

    def item_of(self, org: str, namespace: str, row: Any) -> Any:
        assert (org, namespace) == (ORG, NS)
        return SimpleNamespace(
            source_uri=row["source_uri"], mirrored=True, copy_namespace=row["namespace"]
        )

    async def verify(
        self, item: Any, reach: Any, *, deadline: float, audit_namespace: str
    ) -> Fresh | FreshUnavailable:
        self.verified.append(item.source_uri)
        self.deadlines.append(deadline)
        assert audit_namespace == MIRROR
        if self.probe is not None:
            self.seen.append(self.probe())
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
        lambda auth: SimpleNamespace(audience=fake.audience, list_reader=lambda: (ANN.subject, "")),
    )
    return fake


@pytest.fixture
def reader() -> Iterator[None]:
    with acting_as(principal("viewer", namespaces=(NS,), subject=ANN.subject)):
        yield


def _candidate(n: int) -> dict[str, Any]:
    return {
        "namespace": MIRROR,
        "source_uri": _uri(n),
        "chunk_idx": 0,
        "revision": 0,
        "doc_version": 1,
    }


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
    assert plan.recheck_ages == {(MIRROR, SOURCE_ID): plan_app.RecheckAge(600, "gdrive")}
    mirror.age = 0
    assert asyncio.run(_plan()).recheck_ages == {}


def test_a_rows_age_names_its_kind_and_a_connected_accounts_owner() -> None:
    row = {"credential_mode": "shared", "recheck_after_s": 60, "kind": "gdrive"}
    assert plan_app.recheck_age(row) == plan_app.RecheckAge(60, "gdrive")
    # The registry's own reading: `source_kind`, else the legacy `kind`.
    assert plan_app.recheck_age({**row, "source_kind": "slack"}) == plan_app.RecheckAge(60, "slack")
    connected = {**row, "credential_mode": "connected", "owner_subject": "user:ann"}
    assert plan_app.recheck_age(connected) == plan_app.RecheckAge(60, "gdrive", "user:ann")
    assert plan_app.recheck_age({**row, "recheck_after_s": 0}) is None
    assert plan_app.recheck_age({**row, "credential_mode": "worker"}) is None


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

    def deadline(*, waited: float = 0.0) -> float:
        assert waited == 0.0
        return 1234.5

    monkeypatch.setattr(permission_recheck, "recheck", recheck)
    monkeypatch.setattr(permission_recheck, "deadline", deadline)
    assert _served([1, 2]) == ([[_uri(1), _uri(2)]], {})
    assert calls == [(ORG, [(NS, _uri(1)), (NS, _uri(2))], calls[0][2], 1234.5)]
    assert calls[0][2] is not None and calls[0][2].subject == ANN.subject
    assert mirror.page_reads == [[(MIRROR, _uri(1)), (MIRROR, _uri(2))]]


def test_a_bound_fetch_asks_under_the_live_timeout_not_its_budget(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    """A `knowledge.get` budget is shorter than a search section's reserve. Fails when it
    bounds the recheck, whose deadline is then the moment it starts: every ask ends at
    once and every copy past the age is withheld."""
    with genai.cleared_identity():
        genai.set_identity(org=ORG, namespace=NS, operation="knowledge.get")
        assert _served([1]) == ([[_uri(1)]], {})
    assert upstream.verified == [_uri(1)]
    assert upstream.deadlines[0] > time.monotonic()


def test_a_plans_asks_wait_at_most_the_live_timeout_together(
    mirror: _Mirror, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two checks of one plan, 10 s apart, under a live timeout of 5 s, whose first ask
    waits 2 s: the second ask ends 3 s after it starts, the time between the asks taken
    off nothing. Fails when each ask gets the whole timeout, so that a read that asks
    twice (a listing's second pass, a search's next copy) waits twice as long."""
    clock, deadlines = [100.0], []

    async def recheck(
        org: str, targets: Any, *, auth: Any, deadline: float
    ) -> list[permission_recheck.RecheckOutcome]:
        deadlines.append(deadline)
        clock[0] += 2.0
        return ["admits"] * len(targets)

    monkeypatch.setattr(permission_recheck, "recheck", recheck)
    monkeypatch.setattr(settings, "knowledge_live_search_timeout_s", 5.0)
    frozen = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(plan_app, "time", frozen)
    monkeypatch.setattr(permission_recheck, "time", frozen)

    async def run() -> None:
        plan = await _plan()
        await plan.check([_candidate(1)])
        clock[0] += 10.0  # the read's other work
        await plan.check([_candidate(2)])

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect():
        asyncio.run(run())
    assert deadlines == [105.0, 115.0]


def test_a_plan_that_follows_another_waits_what_it_left_of_the_live_timeout(
    mirror: _Mirror, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two plans of one request under a live timeout of 5 s: the first plan's ask waits
    2 s, and the second plan follows it and checks 10 s later, so its ask ends 3 s after
    it starts: the two plans wait the timeout once together."""
    clock, deadlines = [100.0], []

    async def recheck(
        org: str, targets: Any, *, auth: Any, deadline: float
    ) -> list[permission_recheck.RecheckOutcome]:
        deadlines.append(deadline)
        clock[0] += 2.0
        return ["admits"] * len(targets)

    monkeypatch.setattr(permission_recheck, "recheck", recheck)
    monkeypatch.setattr(settings, "knowledge_live_search_timeout_s", 5.0)
    frozen = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(plan_app, "time", frozen)
    monkeypatch.setattr(permission_recheck, "time", frozen)

    async def run() -> None:
        first = await _plan()
        await first.check([_candidate(1)])
        clock[0] += 10.0  # the request's other work
        second = await _plan()
        second.follow([first])
        await second.check([_candidate(2)])

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect():
        asyncio.run(run())
    assert deadlines == [105.0, 115.0]


def test_a_check_made_while_a_copy_is_asked_about_takes_no_answer_for_it(
    mirror: _Mirror, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second check of the plan runs while its first ask is in flight. Fails when the
    plan records the copy as having no answer before its source answers: the second check
    then withholds a copy its source admits."""
    asks: list[int] = []
    during: list[str] = []  # what the check made during the first ask served

    async def run() -> list[str]:
        plan = await _plan()

        async def recheck(
            org: str, targets: Any, *, auth: Any, deadline: float
        ) -> list[permission_recheck.RecheckOutcome]:
            asks.append(len(targets))
            if len(asks) == 1:
                during.extend(a.candidate["source_uri"] for a in await plan.check([_candidate(1)]))
            return ["admits"] * len(targets)

        monkeypatch.setattr(permission_recheck, "recheck", recheck)
        return [a.candidate["source_uri"] for a in await plan.check([_candidate(1)])]

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect() as tally:
        assert asyncio.run(run()) == [_uri(1)]
    assert during == [_uri(1)] and asks == [1, 1] and tally.counts() == {}


def test_a_denied_copy_is_dropped_uncounted_and_asked_once_a_request(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    """Fails when a copy is asked of its source twice in one request, or its row is read
    again for a later check of the same plan."""
    upstream.answers[_uri(2)] = _fresh("no_access")
    served, withheld = _served([1, 2], [2, 3])
    assert served == [[_uri(1)], [_uri(3)]] and withheld == {}
    assert upstream.verified == [_uri(1), _uri(2), _uri(3)]
    assert mirror.page_reads == [[(MIRROR, _uri(1)), (MIRROR, _uri(2))], [(MIRROR, _uri(3))]]


def test_a_failed_row_read_fails_the_plan_closed(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(org: str, addresses: list[tuple[str, str]]) -> list[Any]:
        raise RuntimeError("the read failed")

    monkeypatch.setattr(plan_app.documents, "page_documents", fails)

    async def run() -> tuple[list[Any], bool]:
        plan = await _plan()
        return await plan.check([_candidate(1)]), plan.failed

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect():
        assert asyncio.run(run()) == ([], True)
    assert upstream.verified == []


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


def test_a_read_for_the_person_it_reads_as_withholds_a_copy_past_the_age_unasked(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegated read whose audience is the person it reads as is not narrowed, so it
    reads the mirror, and the live re-read answers for no audience: past the age its
    copies are withheld and the source is not asked. A group audience narrows the read,
    which then reads no mirrored copy at all."""
    person = auth_reach.Reach(
        org=ORG,
        mode="delegated",
        bot="service-account:helper",
        person="ann",
        audience=auth_reach.Audience("user", "ann", "user:ann"),
        reader=ANN.subject,
    )
    assert not person.narrowed
    group = auth_reach.Audience("group", "eng", "group:eng")
    assert dataclasses.replace(person, audience=group).narrowed
    # The broker's own reach of the request, cut to the bound audience.
    monkeypatch.setattr(permission_recheck.broker, "request_reach", request_reach)
    with auth_reach.bound(person):
        assert _served([1, 2]) == ([[]], {"recheck_unavailable": 2})
    assert upstream.verified == [] and mirror.page_reads == []


def test_a_copy_its_kinds_reader_cannot_reread_is_withheld_unread_and_unasked(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    """A chat source's reader re-reads a thread, never a channel-day, whose address the
    copies here hold: past the age they are withheld before any row read."""
    mirror.kind = "slack"
    assert _served([1, 2]) == ([[]], {"recheck_unavailable": 2})
    assert upstream.verified == [] and mirror.page_reads == []


def test_a_shared_copy_whose_reader_reads_no_access_list_is_withheld_unread_and_unasked(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the item's current access list could admit the caller to a shared source's
    copy, so the live re-read of a kind whose reader reads none gives no answer before any
    upstream call: past the age such copies are withheld before any row read. Fails when
    the plan reads their rows and asks."""
    entry = read_item.reader_for("gdrive")
    assert entry is not None
    monkeypatch.setitem(read_item.READERS, "gdrive", dataclasses.replace(entry, reads_access=False))
    assert _served([1, 2]) == ([[]], {"recheck_unavailable": 2})
    assert upstream.verified == [] and mirror.page_reads == []


# ---- a discovery read asks once its stream is closed, about what it shows ----


class _Stream:
    """A mirror stream of `rows`, as `store.candidates` opens one, that records whether it
    is open, an open one holding one of the process's stream slots, and how often it was
    opened."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.open, self.opened = rows, False, 0

    @contextlib.asynccontextmanager
    async def __call__(self, *_: Any, **__: Any) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        async def rows() -> AsyncIterator[dict[str, Any]]:
            for row in self.rows:
                yield row

        self.open = True
        self.opened += 1
        try:
            yield rows()
        finally:
            self.open = False


def _org_wide(mirror: _Mirror) -> None:
    """Copy 2 is shared with the reader's whole domain on a source that does not opt in,
    and names no reader: a fetch by address serves it, and search and listing leave it
    out (`discoverable`)."""
    mirror.lists[_uri(2)] = AccessList(domains=("example.com",))


async def _no_statement(*_: Any, **__: Any) -> tuple[str, dict[str, Any]]:
    """`source_search._statement`, which a `_Stream` ignores. Async as the real one is:
    a stand-in that answers a tuple fails the leg's await, and the plan with it."""
    return "", {}


# Asks for the exact scan, whose one stream over the whole mirror `_Stream` stands in for.
_QUERY = HybridSearchQuery(ORG, (NS,), "m", [1.0], 10, brute_force=True)


def test_search_asks_with_its_stream_closed_about_the_copies_it_shows(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source is asked while a discovery stream is open or under the plan's
    lock, or when search asks about, or counts, a copy it leaves out."""
    _org_wide(mirror)
    upstream.answers[_uri(1)] = FreshUnavailable(reason="rate_limited")
    stream = _Stream([_candidate(1), _candidate(2), _candidate(3)])
    monkeypatch.setattr(source_search.store, "candidates", stream)
    monkeypatch.setattr(source_search, "_statement", _no_statement)

    async def run() -> list[str]:
        plan = await _plan()
        upstream.probe = lambda: (stream.open, plan._checking.locked())
        pools = await source_search.discover(plan, _QUERY, legs=("semantic",), limit=10)
        return [item.candidate["source_uri"] for item in pools["semantic"]]

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect() as tally:
        assert asyncio.run(run()) == [_uri(3)]
    assert tally.counts() == {"recheck_unavailable": 1}
    assert upstream.verified == [_uri(1), _uri(3)]
    assert upstream.seen == [(False, False)] * 2


def test_a_fetch_by_address_asks_about_a_copy_search_leaves_out(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    _org_wide(mirror)
    upstream.answers[_uri(2)] = FreshUnavailable(reason="rate_limited")
    assert _served([2]) == ([[]], {"recheck_unavailable": 1})
    assert upstream.verified == [_uri(2)]


def _searched(monkeypatch: pytest.MonkeyPatch, *uris: str) -> tuple[list[str], dict[str, int]]:
    """The copies one leg of a search keeps of a stream of the first chunks of `uris`, in
    its order, from one plan in one request, and what the request counted withheld."""
    stream = _Stream([{**_candidate(1), "source_uri": uri} for uri in uris])
    monkeypatch.setattr(source_search.store, "candidates", stream)
    monkeypatch.setattr(source_search, "_statement", _no_statement)

    async def run() -> list[str]:
        pools = await source_search.discover(await _plan(), _QUERY, legs=("semantic",), limit=10)
        return [item.candidate["source_uri"] for item in pools["semantic"]]

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect() as tally:
        return asyncio.run(run()), tally.counts()


def _listed(monkeypatch: pytest.MonkeyPatch, *numbers: int, other: Sequence[int] = ()) -> _Stream:
    """The listing stream of the copies `numbers`, and `other` of the second source, in
    its order: by served address, then by the copy's own. No stored document shadows a
    copy."""
    uris = [_uri(n) for n in numbers] + [_uri(n, OTHER_ID) for n in other]
    rows = [
        {
            "namespace": MIRROR,
            "source_uri": uri,
            "public_namespace": NS,
            "public_uri": uri.rpartition("#")[0],
        }
        for uri in uris
    ]
    stream = _Stream(sorted(rows, key=lambda row: (row["public_uri"], row["source_uri"])))
    monkeypatch.setattr(source_listing.store, "list_candidates", stream)
    monkeypatch.setattr(source_listing.store, "ordinary_families", _no_families)
    return stream


async def _no_families(org: str, families: list[Any], **_: Any) -> set[Any]:
    return set()


def _at(n: int) -> Position:
    """The place of copy `n` in a list by write time."""
    return (NOW.replace(tzinfo=None), NS, _uri(n).rpartition("#")[0])


def _selected(
    stream: _Stream,
    upstream: _Upstream,
    limit: int,
    *,
    cursor: Position | None = None,
    source_id: str | None = SOURCE_ID,
) -> tuple[list[str], Position | None, dict[str, int]]:
    """The copies a listing of `limit` after `cursor` selects, first listed first, from one
    plan in one request, where it read down to when its page ends short of copies it did
    not read, and what the request counted withheld; each ask records whether the stream
    was open and the plan's lock held."""

    async def run() -> tuple[list[str], Position | None]:
        plan = await _plan()
        upstream.probe = lambda: (stream.open, plan._checking.locked())
        selected, stop = await source_listing.select(
            plan,
            KnowledgeListInput(org=ORG, namespace=NS, limit=limit),
            cursor,
            namespaces=[NS],
            source_id=source_id,
        )
        return [item.candidate["source_uri"] for item in selected], stop

    with request_work.bind(request_work.RequestWork()), coverage_tally.collect() as tally:
        selected, stop = asyncio.run(run())
    return selected, stop, {k: v for k, v in tally.counts().items()}


def test_listing_asks_with_its_stream_closed_about_the_copies_it_shows(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_wide(mirror)
    stream = _listed(monkeypatch, 1, 2)
    assert _selected(stream, upstream, limit=10) == ([_uri(1)], None, {})
    assert upstream.verified == [_uri(1)]
    assert upstream.seen == [(False, False)]


def test_a_listing_reads_on_for_the_copies_its_source_leaves_out(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page of one and the copy past it: copy 3, listed first, is revoked, so a second
    pass from the page's start leaves it out and finds copy 1, the copy past the page.
    Fails when the page is not refilled: it then holds no copy past the page, so the list
    ends there and copy 1 is never listed."""
    upstream.answers[_uri(3)] = _fresh("no_access")
    stream = _listed(monkeypatch, 1, 2, 3)
    assert _selected(stream, upstream, limit=1) == ([_uri(2), _uri(1)], None, {})
    assert upstream.verified == [_uri(3), _uri(2), _uri(1)]
    assert upstream.seen == [(False, False)] * 3
    assert stream.opened == 2


def test_a_listing_reads_the_stream_at_most_reads_max_times_whatever_its_sources_answer(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forty copies whose source fails every recheck, on a page of one: the first pass
    picks the page and the copy past it, and each pass after it leaves out the copies
    dropped before and picks twice as many others as the pass before dropped, 4, 8 and
    16. The page ends short at the last copy the last pass read. Fails when a listing
    reads on past `READS_MAX` passes, or stops before them."""
    numbers = range(10, 50)
    for n in numbers:
        upstream.answers[_uri(n)] = FreshUnavailable(reason="rate_limited")
    stream = _listed(monkeypatch, *numbers)
    assert _selected(stream, upstream, limit=1) == ([], _at(20), {"recheck_unavailable": 30})
    # Listed by served address, last first.
    assert upstream.verified == [_uri(n) for n in range(49, 19, -1)]
    assert stream.opened == source_listing.READS_MAX == 4


def test_a_listing_reads_on_past_the_copies_its_sources_drop_to_the_copies_it_serves(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copies 4 to 9 of a source whose rechecks all fail, listed above copies 1 to 3 of a
    source with no age: a page of one loses all six over two passes, and a third pass
    leaves them out and serves the other source's copies, with no place the mirror was
    read down to. Fails when the page ends short at copy 4, a copy the caller is not
    served, whose place would then end the page and start the next."""
    mirror.other = True
    for n in range(4, 10):
        upstream.answers[_uri(n)] = FreshUnavailable(reason="rate_limited")
    stream = _listed(monkeypatch, *range(4, 10), other=range(1, 4))
    selected = _selected(stream, upstream, limit=1, source_id=None)
    assert selected == ([_uri(3, OTHER_ID), _uri(2, OTHER_ID)], None, {"recheck_unavailable": 6})
    assert len(upstream.verified) == 6 and stream.opened == 3


def test_a_listing_keeps_the_copies_it_serves_when_its_passes_end_short(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copy 49 is admitted and the thirty-nine below it get no answer: every pass keeps
    copy 49 and the last ends short at copy 34, the last it read. Fails when a pass drops
    a copy an earlier one kept, or the page ends anywhere but where the last pass
    stopped, which the list positions no cursor at while the page serves a row."""
    for n in range(10, 49):
        upstream.answers[_uri(n)] = FreshUnavailable(reason="rate_limited")
    stream = _listed(monkeypatch, *range(10, 50))
    selected = _selected(stream, upstream, limit=1)
    assert selected == ([_uri(49)], _at(34), {"recheck_unavailable": 15})
    assert upstream.verified == [_uri(n) for n in range(49, 33, -1)]
    assert stream.opened == 4


def test_a_listing_whose_last_pass_reads_every_copy_ends_with_no_place(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twenty copies whose source fails every recheck, on a page of one: the first three
    passes drop fourteen, and the last reads the six left, fewer than it may pick. The
    page is empty, and the list ends with no place it was read down to. Fails when a page
    whose last pass read every copy names a place, which would list a next page of
    nothing."""
    for n in range(10, 30):
        upstream.answers[_uri(n)] = FreshUnavailable(reason="rate_limited")
    stream = _listed(monkeypatch, *range(10, 30))
    assert _selected(stream, upstream, limit=1) == ([], None, {"recheck_unavailable": 20})
    assert upstream.verified == [_uri(n) for n in range(29, 9, -1)]
    assert stream.opened == source_listing.READS_MAX


def _written(mirror: _Mirror, hours: dict[str, float]) -> None:
    """Each copy written the given hours before NOW."""
    for uri, before in hours.items():
        mirror.written[uri] = NOW - timedelta(hours=before)


def _place(mirror: _Mirror, uri: str) -> Position:
    """The place of the copy at `uri` in a list by write time, as a cursor holds it."""
    return (mirror.written[uri].replace(tzinfo=None), NS, uri.rpartition("#")[0])


def test_a_later_pass_serves_an_address_from_its_next_copy_whatever_the_page_holds(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source with an age revokes its copies 5, 4 and 3, written at 10:00, 9:00 and
    8:00; a source with none holds copy 3 at 7:30, and 2 and 1 below it. The first pass of
    a page of one loses 5 and 4; the second loses the first copy of 3 with the page and the
    copy past it kept below it, and serves 3 from its other copy, above them. Fails when a
    pass ends once it holds enough copies: 3 is then on no page."""
    mirror.other = True
    _written(
        mirror,
        {
            _uri(5): 2,
            _uri(4): 3,
            _uri(3): 4,
            _uri(3, OTHER_ID): 4.5,
            _uri(2, OTHER_ID): 5,
            _uri(1, OTHER_ID): 6,
        },
    )
    for n in (5, 4, 3):
        upstream.answers[_uri(n)] = _fresh("no_access")
    stream = _listed(monkeypatch, 5, 4, 3, other=[3, 2, 1])
    selected = _selected(stream, upstream, limit=1, source_id=None)
    assert selected == ([_uri(3, OTHER_ID), _uri(2, OTHER_ID)], None, {})
    assert upstream.verified == [_uri(5), _uri(4), _uri(3)]
    assert stream.opened == 2


def test_a_walk_serves_an_address_whose_newer_copy_above_the_cursor_is_revoked(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 3 is held by a source with an age, whose copy is newer than item 2 and is
    revoked, and by a source with none, whose copy is older than item 2. Read a page of one
    at a time, each page in a request of its own, the list serves every item once, 3 after
    2 from its other copy. Fails when a page judges an address by a copy above the cursor
    that its request never asked about, which leaves 3 off every page."""
    mirror.other = True
    _written(
        mirror,
        {
            _uri(4, OTHER_ID): 1,
            _uri(3): 1.5,
            _uri(2, OTHER_ID): 2,
            _uri(3, OTHER_ID): 3,
            _uri(1, OTHER_ID): 4,
        },
    )
    upstream.answers[_uri(3)] = _fresh("no_access")
    stream = _listed(monkeypatch, 3, other=[4, 3, 2, 1])
    served: list[str] = []
    cursor: Position | None = None
    for _ in range(5):
        selected, stop, withheld = _selected(
            stream, upstream, limit=1, cursor=cursor, source_id=None
        )
        assert stop is None and withheld == {}
        served += selected[:1]
        if len(selected) < 2:
            break
        cursor = _place(mirror, selected[0])
    assert served == [_uri(n, OTHER_ID) for n in (4, 2, 3, 1)]


def test_a_walk_through_the_list_serves_every_row_it_can_once(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.list` read a page of one at a time by its cursor, each page a request of
    its own, over two stored documents and a mirror whose sources drop copies: copy 9 and
    the newer copy of item 8 are revoked, copy 6 gets no answer, and item 8 is served from
    its other copy, written below copy 5. Every row a caller can be served is listed once,
    in the list's order, and no dropped copy is. The copies' projection reads and the
    page's proofs are stubs. Fails when a page skips a servable row, serves one twice, or
    places a page's end at a copy left out."""
    mirror.other = True
    _written(
        mirror,
        {
            _uri(9): 1,
            _uri(8): 2,
            _uri(7, OTHER_ID): 3,
            _uri(6): 4,
            _uri(5): 5,
            _uri(8, OTHER_ID): 7,
            _uri(3, OTHER_ID): 9,
        },
    )
    for n in (9, 8):
        upstream.answers[_uri(n)] = _fresh("no_access")
    upstream.answers[_uri(6)] = FreshUnavailable(reason="rate_limited")
    _listed(monkeypatch, 9, 8, 6, 5, other=[8, 7, 3])
    stored = [_stored_row("doc://a", 2.5), _stored_row("doc://b", 8)]

    async def ordinary(
        org: str, namespaces: list[str], *, cursor: Position | None = None, limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        def place(row: dict[str, Any]) -> Position:
            return list_order.position("ingested", row, row["namespace"], row["source_uri"])

        rows = sorted(stored, key=place, reverse=True)
        if cursor is not None:
            after = (to_naive_utc_second(cursor[0]), *cursor[1:])
            rows = [row for row in rows if place(row) < after]
        return rows[:limit]

    async def prepare(org: str, namespaces: list[str]) -> plan_app.ReadPlan:
        plan = await _plan()
        plan.marked = True
        return plan

    async def materialize(
        plan: plan_app.ReadPlan, items: list[Any], input: KnowledgeListInput
    ) -> source_listing.Listing:
        rows = [
            {
                **_stored_row(source_listing._family(item)[1], 0),
                "source_class": "imported",
                "ingested_at": item.document["ingested_at"],
                "dated_at": item.document["ingested_at"],
            }
            for item in items
        ]
        return source_listing.Listing(rows, ListProofs(plan, False, ()))  # type: ignore[arg-type]

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace]

    monkeypatch.setattr(document_reads, "readable_namespaces", readable)
    monkeypatch.setattr(plan_app, "prepare", prepare)
    monkeypatch.setattr(stored_documents, "list_with_chunk_counts", ordinary)
    monkeypatch.setattr(source_listing, "_materialize", materialize)
    served: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        with request_work.bind(request_work.RequestWork()), coverage_tally.collect():
            page = asyncio.run(
                document_reads.handle_knowledge_list(
                    KnowledgeListInput(org=ORG, namespace=NS, limit=1, cursor=cursor)
                )
            )
        served += [row.source_uri for row in page.rows]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert cursor is None
    expected = ["doc://a", "gdrive:file-7", "gdrive:file-5", "gdrive:file-8", "doc://b"]
    assert served == [*expected, "gdrive:file-3"]


def _stored_row(uri: str, hours: float) -> dict[str, Any]:
    """A stored document's list row, written the given hours before NOW."""
    at = NOW - timedelta(hours=hours)
    return {
        "namespace": NS,
        "source_uri": uri,
        "title": uri,
        "source_class": "asserted",
        "description": "",
        "tags": [],
        "ingested_at": at,
        "dated_at": at,
        "superseded_at": None,
        "chunk_count": 1,
        "version": 1,
        "content_sha256": "",
        "content_preview": "",
    }


def test_a_short_listing_reads_once_for_a_revoked_copy_no_other_source_holds(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that is not full reads the stream again for a copy whose
    address has no other copy to serve."""
    upstream.answers[_uri(2)] = _fresh("no_access")
    stream = _listed(monkeypatch, 1, 2, 3)
    assert _selected(stream, upstream, limit=10) == ([_uri(3), _uri(1)], None, {})
    assert stream.opened == 1


@pytest.mark.parametrize(
    ("answer", "withheld"),
    [
        (_fresh("no_access"), {}),
        (FreshUnavailable(reason="rate_limited"), {"recheck_unavailable": 1}),
    ],
)
def test_every_read_serves_the_other_copy_of_an_item_when_the_newer_ones_source_drops_it(
    mirror: _Mirror,
    upstream: _Upstream,
    reader: None,
    monkeypatch: pytest.MonkeyPatch,
    answer: Fresh | FreshUnavailable,
    withheld: dict[str, int],
) -> None:
    """Two sources hold one item. The newer copy is past its source's age, and its source,
    asked, revokes it or gives no answer; the older copy's source sets no age. A fetch
    serves the older copy, and so do a listing and a search, each in a request of its
    own; the listing picks the older copy's place behind the newer one in the same read.
    Fails when a listing or a search picks the newer copy before its source is asked and
    drops the item with it."""
    mirror.other = True
    mirror.written[_uri(1, OTHER_ID)] = NOW - timedelta(hours=1)
    upstream.answers[_uri(1)] = answer
    older = _uri(1, OTHER_ID)

    stream = _listed(monkeypatch, 1, other=[1])
    assert _selected(stream, upstream, limit=10, source_id=None) == ([older], None, withheld)
    assert stream.opened == 1
    assert _searched(monkeypatch, _uri(1), older) == ([older], withheld)

    async def contents(org: str, namespace: str, uri: str, version: int, revision: int) -> Any:
        return DocumentRow(
            org=org,
            namespace=namespace,
            source_uri=uri,
            doc_id="doc",
            content="text",
            version=version,
            revision=revision,
            ingested_at=NOW,
        )

    async def fetch() -> list[str]:
        got = await source_documents.get(await _plan(), NS, _uri(1).rpartition("#")[0])
        return [] if got is None else [got.admitted.candidate["source_uri"]]

    monkeypatch.setattr(source_documents.store, "contents", contents)
    with request_work.bind(request_work.RequestWork()), coverage_tally.collect() as tally:
        assert asyncio.run(fetch()) == [older]
    assert tally.counts() == withheld
    assert upstream.verified == [_uri(1)] * 3


def test_a_search_asks_about_a_chunks_next_copy_only_once_its_first_is_dropped(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both sources of an item set an age, and the search ranks the newer copy first.
    Fails when it asks about the other copy while the newer one's source admits it."""
    mirror.other, mirror.other_age = True, 600
    older = _uri(1, OTHER_ID)
    assert _searched(monkeypatch, _uri(1), older) == ([_uri(1)], {})
    assert upstream.verified == [_uri(1)]
    upstream.answers[_uri(1)] = _fresh("no_access")
    assert _searched(monkeypatch, _uri(1), older) == ([older], {})
    assert upstream.verified == [_uri(1), _uri(1), older]


def test_a_listing_serves_the_older_copy_of_an_address_when_the_newer_gets_no_answer(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sources hold one item. The newer copy is past its source's age, and no source
    can answer for it (a chat source's reader re-reads no file); the older one's source
    sets no age. A fetch serves the older copy, and so does the listing. Fails when the
    address picks its newer copy before it is settled, which drops the address."""
    mirror.other, mirror.kind = True, "slack"
    mirror.written[_uri(1, OTHER_ID)] = NOW - timedelta(hours=1)
    stream = _listed(monkeypatch, 1, other=[1])
    selected = _selected(stream, upstream, limit=10, source_id=None)
    assert selected == ([_uri(1, OTHER_ID)], None, {"recheck_unavailable": 1})
    assert upstream.verified == [] and mirror.page_reads == []


def test_a_copy_no_source_can_answer_for_takes_no_place_on_a_listings_page(
    mirror: _Mirror, upstream: _Upstream, reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's reader re-reads only the odd copies: the even ones, listed between
    them, are withheld unread and unasked before they are placed, so one pass fills the
    page of one and the copy past it. Fails when they take a place and the page is
    refilled for them."""
    entry = read_item.reader_for("gdrive")
    assert entry is not None
    odd = {_uri(n) for n in (1, 3, 5)}
    monkeypatch.setitem(
        read_item.READERS, "gdrive", dataclasses.replace(entry, binds=odd.__contains__)
    )
    stream = _listed(monkeypatch, *range(1, 7))
    selected = _selected(stream, upstream, limit=1)
    assert selected == ([_uri(5), _uri(3)], None, {"recheck_unavailable": 3})
    assert upstream.verified == [_uri(5), _uri(3)]
    assert mirror.page_reads == [[(MIRROR, _uri(3)), (MIRROR, _uri(5))]]
    assert stream.opened == 1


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
    plan.recheck_ages = {(MIRROR, SOURCE_ID): plan_app.RecheckAge(600, "notion", OWNER)}
    return plan


def _copy(uri: str) -> plan_app.Admitted:
    document = {"namespace": MIRROR, "source_uri": uri, "tags": [f"source-id:{SOURCE_ID}"]}
    access = AccessList(owner=OWNER, emails=("ann@example.com", "bob@example.com"))
    return plan_app.Admitted(NS, {"namespace": MIRROR, "source_uri": uri}, document, access)


def _confirm_past_age(monkeypatch: pytest.MonkeyPatch, auth: Any, served: bool) -> None:
    """`auth` confirms a copy of the connected source past its age: served once the source
    admits it, with one re-read and one row read, or withheld and counted with neither.
    A sign-in subject owns the session it reads in (`own_subject`); a token made from
    another has no session of its own."""
    from server.core.errors import AuthInsufficientError
    from server.knowledge.app import connected_accounts

    reread: list[str] = []

    async def source(org: str, namespace: str, name: str) -> KnowledgeSource:
        return _connected()

    async def own_subject(auth: Any) -> tuple[str, str]:
        if auth.creator:
            raise AuthInsufficientError("no sign-in session")
        return ORG, auth.subject

    async def in_standing(auth: Any, subject: str) -> tuple[str, str]:
        return ORG, subject

    async def rereads(item: Any, *_: Any) -> Fresh:
        reread.append(item.source_uri)
        return _fresh()

    async def admits(namespace: str) -> bool:
        return True

    monkeypatch.setattr(plan_app, "now", lambda: NOW)
    monkeypatch.setattr(read_item, "source", source)
    monkeypatch.setattr(connected_accounts, "own_subject", own_subject)
    monkeypatch.setattr(connected_accounts, "_subject_in_standing", in_standing)
    monkeypatch.setattr(fresh, "_reread", rereads)
    monkeypatch.setattr(
        permission_recheck.broker,
        "request_reach",
        lambda auth: SimpleNamespace(
            org=ORG,
            reader=auth.subject,
            audience="",
            narrowed=False,
            unreadable=False,
            admits=admits,
            list_reader=lambda: (auth.subject, ""),
        ),
    )

    read: list[tuple[str, str]] = []

    async def page_documents(org: str, addresses: list[tuple[str, str]]) -> list[Any]:
        read.extend(addresses)
        return [_page_row(uri, "notion", "pages") for _, uri in addresses]

    monkeypatch.setattr(plan_app.documents, "page_documents", page_documents)
    copy = _copy(f"notion:page-1#{SOURCE_ID}")
    with (
        acting_as(auth),
        request_work.bind(request_work.RequestWork()),
        coverage_tally.collect() as tally,
    ):
        kept = asyncio.run(_held_plan().confirm([copy]))
    assert kept == ([copy] if served else [])
    assert tally.counts() == ({} if served else {"recheck_unavailable": 1})
    assert reread == ([copy.candidate["source_uri"]] if served else [])
    assert read == ([(MIRROR, copy.candidate["source_uri"])] if served else [])


@pytest.mark.parametrize(("subject", "served"), [(OWNER, True), ("user:bob", False)])
def test_a_connected_sources_copy_past_the_age_reaches_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, subject: str, served: bool
) -> None:
    """The live re-read refuses every reader but the account's owner before any upstream
    call, so past the age a non-owner's copy is withheld and counted with no row read, and
    the owner's is served once the source admits it."""
    _confirm_past_age(monkeypatch, principal("viewer", namespaces=(NS,), subject=subject), served)


@pytest.mark.parametrize("live_accounts", [True, False])
def test_a_connected_sources_copy_past_the_age_reaches_its_owners_personal_agent_token(
    monkeypatch: pytest.MonkeyPatch, live_accounts: bool
) -> None:
    """The owner's personal agent token reads their connected account live when it carries
    `live_accounts` (`connected_accounts.reading_subject`), so past the age its copy is
    asked of the source and served as the owner's session's is; without the claim it is
    withheld and counted, as for any reader but the owner."""
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    agent = principal(
        "viewer",
        namespaces=(NS,),
        subject="sa:laptop",
        creator=OWNER,
        parents=("login-1",),
        parent_subjects=(OWNER,),
        parent_iats=(int(time.time()),),
        issued_at=int(time.time()),
        reads_as_creator=True,
        live_accounts=live_accounts,
    )
    _confirm_past_age(monkeypatch, agent, live_accounts)
