"""`instance.absorb`: the handler that queues an absorb with its credentials sealed, and the
`instance_transfers` worker that runs `loom instance absorb`'s engine for it, over the
in-memory ledger of `test_instance_transfers`."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import importlib
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, get_args

import pytest

from server.cli import consolidate_ch as cc
from server.cli import instance_absorb as ia
from server.cli import instance_jobs, move_ch
from server.core import absorbs_here
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR, REPO_ROOT
from server.core.secrets_at_rest import unseal
from server.identity.api.models_instance import (
    AbsorbSource,
    InstanceAbsorbInput,
    TransferGetInput,
    TransferKind,
    TransferListInput,
)
from server.identity.app import instance_transfers as h
from server.identity.domain import absorb_source, transfer_jobs
from server.identity.store import instance_transfers as transfers_store
from server.identity.store import pg_transfers
from server.operations.base import Role
from server.settings import settings
from tests.unit._absorb_client import FakeClient, Runner, absorb_runner, opening
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal
from tests.unit.test_instance_transfers import _pass, _Store, ledger  # noqa: F401 — the fixture

URL = "https://loom@ch.team-a:8443/loom"


# When the source's row of a refusal was written.
_TAKEN_AT = datetime(2030, 1, 1)


@pytest.fixture(autouse=True)
def _first_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each pass here runs with no abandon of it begun, and with the source not moved away
    and no org of it taken by an absorb into another deployment; the cases of those set
    them, and `test_absorb_tables` runs them on real rows."""
    monkeypatch.setattr(cc, "abandon_begun", lambda client, database, absorb_id: False)
    monkeypatch.setattr(ia, "_refuse_moved_away", lambda src, database, dst, here: None)
    monkeypatch.setattr(ia, "_refuse_absorbed_elsewhere", lambda checked, orgs: None)


@pytest.fixture
def fleet(
    ledger: _Store,  # noqa: F811 — the fixture imported above
    monkeypatch: pytest.MonkeyPatch,
) -> _Store:
    """Every replica runs the absorb's columns, and a run that applies finds every
    configured org's directory row in place (`ia.give_rows_back`, which
    test_a_worker_run_that_applies_gives_rows_back_under_the_lease_once_it_ended runs)."""

    async def give_rows_back(say: Any) -> None:
        pass

    ledger.fleet = h.ABSORB_MIGRATION
    monkeypatch.setattr(ia, "give_rows_back", give_rows_back)
    return ledger


def test_the_absorb_migration_is_the_one_that_adds_its_columns() -> None:
    (path,) = MIGRATIONS_DIR.glob(f"{h.ABSORB_MIGRATION:03d}_*.sql")
    text = path.read_text()
    for column in ("source", "sealed"):
        assert re.search(rf"instance_transfers ADD COLUMN IF NOT EXISTS {column} String", text)


def test_the_pages_name_the_absorb_migration() -> None:
    """The consolidation page and the rolling-upgrades rule name the migration by number, so
    a renumbered migration moves them too."""
    page = (REPO_ROOT / "docs/operations/consolidation.md").read_text()
    assert f"runs below migration {h.ABSORB_MIGRATION} or no heartbeat" in page
    rules = (REPO_ROOT / "docs/architecture/rolling-upgrades.md").read_text()
    start = rules.index("**Deployment moves and absorbs**")
    rule = " ".join(rules[start : rules.index("\n\n", start)].split())
    assert f"`{h.ABSORB_MIGRATION}_deployment_moves.sql`" in rule
    assert f"schema version below {h.ABSORB_MIGRATION}," in rule
    assert f"runs below {h.ABSORB_MIGRATION} or no heartbeat" in rule
    # The Postgres migration the rule names is the one that creates `loom.absorb_copies`.
    (pg_file,) = re.findall(r"`(\d{3}_absorb_copies\.sql)`", rule)
    pg_text = (PG_MIGRATIONS_DIR / pg_file).read_text()
    assert re.search(r"CREATE TABLE IF NOT EXISTS (loom\.)?absorb_copies\b", pg_text)
    # The upgrades page cites the rule by its place in the list.
    (number,) = re.findall(r"^(\d+)\. \*\*Deployment moves and absorbs\*\*", rules, re.M)
    upgrades = " ".join((REPO_ROOT / "docs/operations/upgrades.md").read_text().split())
    assert (
        f"them outright ([rolling upgrades](../architecture/rolling-upgrades.md), rule {number})."
        in upgrades
    )


def test_retention_of_their_own_is_read_from_the_source_s_authority() -> None:
    """Under the Postgres authority the check reads the source's Postgres, which keeps an
    org's retention past the upgrade's copy and its namespaces ahead of their mirror; under
    the ClickHouse authority it reads its ClickHouse."""

    class Rows:
        def __init__(self, rows: list[tuple[str, str]] | None) -> None:
            self.rows = rows

        def query(self, sql: str, parameters: Any) -> Any:
            assert self.rows is not None, "read the source's ClickHouse"
            return type("Result", (), {"result_rows": self.rows})

    class Side:
        def own_retention(self, orgs: list[str]) -> list[str]:
            return ["acme/team"]

    unread = Rows(None)
    with pytest.raises(ia.AbsorbRefused, match="retention of their own: acme/team\\."):
        ia._refuse_custom_retention(unread, "loom", ["acme"], Side())  # type: ignore[arg-type]
    held = Rows([("acme", ""), ("acme", "team")])
    with pytest.raises(ia.AbsorbRefused, match="retention of their own: acme, acme/team\\."):
        ia._refuse_custom_retention(held, "loom", ["acme"], None)
    ia._refuse_custom_retention(Rows([]), "loom", ["acme"], None)


class _SourceClient(FakeClient):
    def query(self, sql: str, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        assert "erasure_requests FINAL" in sql
        return SimpleNamespace(result_rows=[])


def _checked(side: Any = None, held: tuple[str, ...] = ("acme",)) -> Any:
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    return ia._Checked(
        (_SourceClient(), endpoint),
        (FakeClient(), endpoint),
        side,
        "d",
        list(held),
        ia._Telemetry("", ""),
    )


def test_a_named_absorb_whose_source_holds_only_its_orgs_finds_its_landing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`absorb` keys a pass by `_absorb_key`: a pass of acme, whose source let its other
    orgs go since acme's absorb landed, finds that landing, not a record of the whole
    source whose first pass would refuse the rows acme's absorb copied."""
    named = "absorb:d:acme"
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked())
    monkeypatch.setattr(
        cc,
        "recorded",
        lambda client, db, key: (
            {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)} if key == named else {}
        ),
    )
    monkeypatch.setattr(
        ia, "_move_row", lambda client, db, key, role: {"state": "moved"} if key == named else None
    )
    lines: list[str] = []
    request = ia.Request(clickhouse="http://source:8123", orgs=["acme"], dry_run=True)
    assert ia.absorb(request, say=lines.append).orgs == ["acme"]
    assert lines[-1] == "✓ acme were absorbed here already"


def test_a_pass_refuses_under_an_abandon_begun_or_orgs_an_absorb_elsewhere_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before it reads its record, `absorb` refuses while an abandon of the absorb began here
    and did not end, whose units may be gone before what they copied, and refuses a source
    moved away or orgs an absorb into another deployment took from it, naming the abandon
    of an absorb of them begun here."""
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked())
    monkeypatch.setattr(ia, "_absorb_key", lambda checked, orgs: "absorb:d:acme")
    monkeypatch.setattr(cc, "recorded", lambda *args: pytest.fail("the record was read"))
    marked: list[str] = []
    monkeypatch.setattr(cc, "abandon_begun", lambda client, db, key: not marked.append(key))
    request = ia.Request(clickhouse="http://source:8123", orgs=["acme"])
    with pytest.raises(
        ia.AbsorbRefused,
        match=re.escape(
            "an abandon of the absorb absorb:d:acme began here and did not end: finish it "
            "with `loom instance absorb --abandon absorb:d:acme`, then absorb again"
        ),
    ):
        ia.absorb(request)
    assert marked == ["absorb:d:acme"]
    monkeypatch.setattr(cc, "abandon_begun", lambda client, db, key: False)
    asked: list[list[str]] = []

    def elsewhere(checked: Any, orgs: list[str]) -> None:
        asked.append(orgs)
        raise ia._Taken(
            "an absorb into b took acme", "absorb them from its stores", ": ", orgs, at=_TAKEN_AT
        )

    monkeypatch.setattr(ia, "_refuse_absorbed_elsewhere", elsewhere)
    begun: dict[str, list[str]] = {}
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: begun)
    landed: list[str] = []
    monkeypatch.setattr(ia, "_landed", lambda client, db, key: key in landed)
    monkeypatch.setattr(
        ia,
        "_landed_rows",
        lambda client, db, prefix: [
            {"move_id": k, "updated_at": datetime(2029, 1, 1)}
            for k in landed
            if k.startswith(prefix)
        ],
    )
    # The source holds no fence of an absorb that landed here.
    monkeypatch.setattr(ia, "_move_row", lambda client, db, key, role: None)
    with pytest.raises(ia.AbsorbRefused, match="^an absorb into b took acme: absorb them from"):
        ia.absorb(request)
    # An absorb of them begun here keeps what it copied: the refusal says how to let it go.
    begun["absorb:d:acme"] = ["acme"]
    let_go = (
        "an absorb into b took acme: absorb them from its stores; the claim of the absorb "
        "absorb:d:acme begun here is let go by `loom instance absorb --abandon "
        "'absorb:d:acme' --apply`, which deletes what its passes copied"
    )
    with pytest.raises(ia.AbsorbRefused, match=re.escape(let_go) + "$"):
        ia.absorb(request)
    # Another absorb of the source that landed here serves globex alone: the orgs refused
    # are not served here, and the refusal keeps its advice.
    landed.append("absorb:d:globex")
    records = {"absorb:d:globex": ["globex"], "absorb:d:acme": ["acme"]}
    monkeypatch.setattr(
        cc,
        "recorded",
        lambda client, db, key: {cc.ORGS_RECORD: cc.Done(json.dumps(records[key]), 1, 0)},
    )
    with pytest.raises(ia.AbsorbRefused, match=re.escape(let_go) + "$"):
        ia.absorb(request)
    # One that landed here serves its orgs, as the other deployment does: no abandon lets
    # it go, and the refusal says both serve the orgs it refused that the record names.
    landed.append("absorb:d:acme")
    with pytest.raises(
        ia.AbsorbRefused,
        match=re.escape(
            "an absorb into b took acme. An absorb brought acme here as well: keep each org on "
            "one deployment, and delete it on the other with org.delete"
        )
        + "$",
    ):
        ia.absorb(request)
    assert asked == [["acme"]] * 4
    # A source moved away, or taken whole, which `_checked` found, is refused at the same
    # step with the same hint, which a rerun of a pass `_Landing.refuse_taken_meanwhile`
    # refused reads again.
    landed.clear()
    monkeypatch.setattr(ia, "_refuse_absorbed_elsewhere", lambda checked, orgs: None)
    moved = ia._Taken("moved away", "Absorb from the stores it moved to", at=_TAKEN_AT)
    gone = dataclasses.replace(_checked(), moved_away=moved)
    monkeypatch.setattr(ia, "_checked", lambda request, say: gone)
    with pytest.raises(
        ia.AbsorbRefused,
        match=re.escape(
            "moved away. Absorb from the stores it moved to; the claim of the absorb "
            "absorb:d:acme begun here is let go"
        ),
    ):
        ia.absorb(request)

    # Once a last pass committed the absorb's Postgres copy, the orgs it brought are served
    # here too: the refusal says so in place of its own advice, and names no abandon.
    class Side:
        def copied_orgs(self, key: str) -> list[str] | None:
            return ["acme"]

    served = dataclasses.replace(_checked(Side()), moved_away=moved)
    monkeypatch.setattr(ia, "_checked", lambda request, say: served)
    with pytest.raises(
        ia.AbsorbRefused,
        match=re.escape(
            "moved away. An absorb brought acme here as well: keep each org on one "
            "deployment, and delete it on the other with org.delete"
        )
        + "$",
    ):
        ia.absorb(request)


def _departed(
    monkeypatch: pytest.MonkeyPatch, records: dict[str, dict[Any, Any]], held: list[str]
) -> tuple[list[str], list[tuple[str, list[str], list[str]]], Any]:
    """`absorb` over `records` from a source holding `held`; each pass's plan lines, and for
    a pass that runs, its key, orgs and the orgs it deletes the copies of."""
    states: dict[str, str] = {}
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked(None, tuple(held)))
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: records.get(key, {}))
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, db, prefix: {
            k: cc.recorded_orgs(v) for k, v in records.items() if k.startswith(prefix)
        },
    )
    monkeypatch.setattr(
        ia,
        "_move_row",
        lambda client, db, key, role: {"state": states[key]} if key in states else None,
    )
    monkeypatch.setattr(ia, "_preflight", lambda *args, **kwargs: {})
    lines: list[str] = []
    runs: list[tuple[str, list[str], list[str]]] = []

    def run(self: Any, request: Any, done: Any, *args: Any, committed: bool = False) -> Any:
        runs.append((self.absorb_id, self.orgs, self.orgs_left(done, committed)))
        return ia.Outcome(self.orgs)

    monkeypatch.setattr(ia._Landing, "run", run)
    fence: list[list[str]] = []
    monkeypatch.setattr(ia._Fence, "write", lambda self, landed, orgs: fence.append(orgs))

    def absorb(*orgs: str, apply: bool = False) -> list[str]:
        lines.clear()
        request = ia.Request(clickhouse="http://source:8123", orgs=orgs, dry_run=not apply)
        return ia.absorb(request, say=lines.append).orgs

    return lines, runs, (absorb, states, fence)


LEFT = (
    "  globex left the source since an earlier pass: the run deletes what was copied of them here"
)


def test_a_first_pass_whose_own_claim_was_left_behind_is_still_a_first_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first pass of acme stopped after its claim, and the delete of that claim failed
    too: the claim names acme, and no record does. The next run is a first pass again,
    which its own claim does not refuse."""
    named = "absorb:d:acme"
    lines, runs, (absorb, states, fence) = _departed(monkeypatch, {}, ["acme", "zeta"])
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: {named: ["acme"]})
    assert absorb("acme", apply=True) == ["acme"]
    assert runs == [(named, ["acme"], [])]


def test_a_named_absorb_whose_source_let_one_of_its_orgs_go_deletes_its_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass of acme and globex, resumed once the source let globex go, keeps their record
    and leaves globex out of the pass, which deletes what earlier passes copied of it here
    (`_Landing._track_orgs`). So does a pass of acme alone, the one a pass beside the
    absorb is sent to. The record then holds acme, and either pass resumes it. Once it
    landed, a run whose orgs the source deleted since says so instead of refusing, and a
    run naming globex, which the source let go before it landed, answers for acme. A pass
    none of whose orgs the source holds copies nothing and deletes what was copied."""
    named = "absorb:d:acme,globex"
    records = {
        named: {
            cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "globex"]), 2, 0),
            ("memory", "all"): cc.Done("p1", 3, 7),
        }
    }
    held = ["acme", "zeta"]
    lines, runs, (absorb, states, fence) = _departed(monkeypatch, records, held)
    for orgs in (("acme", "globex"), ("acme",)):
        assert (absorb(*orgs), lines) == (["acme"], [LEFT])
        assert absorb(*orgs, apply=True) == ["acme"]
    assert runs == [(named, ["acme"], ["globex"])] * 2
    records[named][cc.ORGS_RECORD] = cc.Done(json.dumps(["acme"]), 1, 0)
    for orgs in (("acme", "globex"), ("acme",)):
        assert (absorb(*orgs), lines) == (["acme"], [])
    # A source that holds neither: the pass copies nothing and deletes what was copied of
    # acme, and refuses once nothing of them is left here.
    held[:] = ["zeta"]
    assert (absorb("acme", "globex"), lines) == (
        ["acme"],
        [
            "  acme left the source since an earlier pass: the run deletes what was copied "
            "of them here and copies nothing"
        ],
    )
    dropped: list[list[str]] = []
    monkeypatch.setattr(
        ia._Landing,
        "_track_orgs",
        lambda self, done, committed, say: dropped.append(self.orgs_left(done, committed)),
    )
    assert absorb("acme", "globex", apply=True) == ["acme"]
    assert (dropped, runs[2:]) == ([["acme"]], [])
    records[named][cc.ORGS_RECORD] = cc.Done(json.dumps([]), 0, 0)
    # What is left of the absorb, its claim and its empty record, goes by its abandon.
    with pytest.raises(ia.AbsorbRefused) as refused:
        absorb("acme", "globex", "acme")
    assert str(refused.value) == (
        f"x holds none of acme, globex now; the claim of the absorb {named} begun here is let "
        f"go by `loom instance absorb --abandon '{named}' --apply`, which deletes what its "
        "passes copied"
    )
    states[named] = "moved"
    records[named][cc.ORGS_RECORD] = cc.Done(json.dumps(["acme", "globex"]), 2, 0)
    assert absorb("acme", "globex", apply=True) == ["acme", "globex"]
    assert (lines, fence) == (["✓ acme, globex were absorbed here already"], [["acme", "globex"]])
    held[:] = ["acme", "zeta"]
    records[named][cc.ORGS_RECORD] = cc.Done(json.dumps(["acme"]), 1, 0)
    fence.clear()
    assert absorb("acme", "globex", apply=True) == ["acme"]
    assert (lines, fence) == (["✓ acme were absorbed here already"], [["acme"]])


def test_a_pass_naming_every_org_resumes_the_whole_absorb_once_the_source_let_one_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass naming acme and globex, every org the source held, keyed the `*` record. Once
    the source let globex go, the same pass, which no longer names exactly what the source
    holds, resumes `*` and deletes globex's copies; a name no pass copied is refused."""
    whole = "absorb:d:*"
    records = {
        whole: {
            cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "globex"]), 2, 0),
            ("memory", "all"): cc.Done("p1", 3, 7),
        }
    }
    held = ["acme"]
    lines, runs, (absorb, _, _) = _departed(monkeypatch, records, held)
    assert (absorb("acme", "globex"), lines) == (["acme"], [LEFT])
    assert absorb("acme", "globex", apply=True) == ["acme"]
    assert runs == [(whole, ["acme"], ["globex"])]
    with pytest.raises(ia.AbsorbRefused, match="--org acmee: x holds no such org"):
        absorb("acme", "acmee")
    # With an org the source took on since, a pass of some orgs is no pass of every org.
    held[:] = ["acme", "initech"]
    with pytest.raises(ia.AbsorbRefused, match="run it again with no --org"):
        absorb("acme")


class _Planned(Exception):
    pass


@pytest.mark.parametrize("postgres", [False, True])
def test_an_org_a_released_source_took_on_comes_once_it_holds_none_of_those_it_gave(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """An absorb of every org the source held landed acme here; the source, released, took
    on globex and let acme go. Under the ClickHouse authority a pass of globex, which brings
    every org the source holds, keys the record of globex and goes on to its plan, where
    the landed record would refuse globex as taken on. Under the Postgres authority, where
    an absorb takes the whole source once, the landed record refuses it toward a merge."""
    whole = "absorb:d:*"
    monkeypatch.setattr(
        ia, "_checked", lambda request, say: _checked(postgres or None, ("globex",))
    )
    monkeypatch.setattr(
        cc,
        "recorded",
        lambda client, db, key: (
            {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)} if key == whole else {}
        ),
    )
    monkeypatch.setattr(
        ia, "_move_row", lambda client, db, key, role: {"state": "moved"} if key == whole else None
    )
    # The landed absorb's record is the one begun here: it brought none of these orgs.
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: {whole: ["acme"]})
    monkeypatch.setattr(ia, "_preflight", lambda *args, **kwargs: {})
    keys: list[str] = []

    def landing(
        checked: Any, orgs: list[str], absorb_id: str, *args: Any, source_org: str, erasures: Any
    ) -> None:
        assert not source_org
        assert not erasures
        keys.append(absorb_id)
        raise _Planned

    monkeypatch.setattr(ia, "_Landing", landing)
    request = ia.Request(clickhouse="http://source:8123", orgs=["globex"], dry_run=True)
    if postgres:
        with pytest.raises(ia.AbsorbRefused, match="holds globex since: merge it with"):
            ia.absorb(request, say=lambda line: None)
        return
    with pytest.raises(_Planned):
        ia.absorb(request, say=lambda line: None)
    assert keys == ["absorb:d:globex"]
    # Without --org too: the pass names every org the source holds.
    with pytest.raises(_Planned):
        ia.absorb(dataclasses.replace(request, orgs=()), say=lambda line: None)
    assert keys == ["absorb:d:globex", "absorb:d:globex"]


def test_a_released_source_s_next_org_names_the_absorb_its_earlier_one_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absorb of every org the source held landed acme; the source, released, let acme
    go and took on globex, whose pass began the record of globex; then it took on beta. A
    first pass of beta and globex, keyed apart from the landed record as globex's was, names
    globex's absorb to finish and beta's --org, where its first pass would refuse globex's
    copied rows as held here toward a merge into rows that absorb still owns."""
    whole, globex = "absorb:d:*", "absorb:d:globex"
    records = {
        whole: {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)},
        globex: {cc.ORGS_RECORD: cc.Done(json.dumps(["globex"]), 1, 0)},
    }
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked(None, ("beta", "globex")))
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: records.get(key, {}))
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, db, prefix: {
            k: cc.recorded_orgs(v) for k, v in records.items() if k.startswith(prefix)
        },
    )
    monkeypatch.setattr(
        ia, "_move_row", lambda client, db, key, role: {"state": "moved"} if key == whole else None
    )
    monkeypatch.setattr(ia, "_target_checks", lambda *a, **k: pytest.fail("ran the first pass"))
    with pytest.raises(ia.AbsorbRefused) as refused:
        ia.absorb(ia.Request(clickhouse="http://source:8123", dry_run=True), say=lambda line: None)
    assert str(refused.value) == (
        "an absorb of globex from x was begun here, which this pass would copy again: run "
        "--org globex until it lands, then bring the others with --org beta"
    )


@pytest.mark.parametrize(
    ("held", "landed", "which", "then"),
    [
        (
            ("acme", "globex"),
            (),
            "an absorb of acme from x was",
            "run --org acme until it lands, then bring the others with --org globex",
        ),
        (
            ("acme", "globex"),
            ("absorb:d:acme",),
            "an absorb of acme from x was",
            "bring the others with --org globex",
        ),
        (
            ("acme", "beta"),
            ("absorb:d:acme", "absorb:d:beta"),
            "absorbs of acme and of beta from x were",
            "each landed here already",
        ),
        (
            ("acme", "beta", "globex"),
            ("absorb:d:beta",),
            "absorbs of acme and of beta from x were",
            "run --org acme until it lands, then bring the others with --org globex",
        ),
    ],
)
def test_a_pass_of_every_org_names_the_absorbs_of_some_begun_here(
    monkeypatch: pytest.MonkeyPatch,
    held: tuple[str, ...],
    landed: tuple[str, ...],
    which: str,
    then: str,
) -> None:
    """A first pass of every org the source holds, once an absorb of some of them was begun
    here, would copy them again, and its first pass would refuse their copied rows as held
    here toward a merge: it names each such absorb, to finish with its own --org, and the
    orgs that come by theirs."""
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked(None, held))
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: {})
    prefixes: list[str] = []

    def begun(client: Any, db: str, prefix: str) -> dict[str, list[str]]:
        prefixes.append(prefix)
        return {"absorb:d:acme": ["acme"], "absorb:d:beta": ["beta"], "absorb:d:zeta": ["zeta"]}

    monkeypatch.setattr(cc, "begun_absorbs", begun)
    monkeypatch.setattr(
        ia,
        "_move_row",
        lambda client, db, key, role: {"state": "moved"} if key in landed else None,
    )
    monkeypatch.setattr(ia, "_target_checks", lambda *a, **k: pytest.fail("ran the first pass"))
    request = ia.Request(clickhouse="http://source:8123", dry_run=True)
    with pytest.raises(ia.AbsorbRefused) as refused:
        ia.absorb(request, say=lambda line: None)
    assert str(refused.value) == f"{which} begun here, which this pass would copy again: {then}"
    assert set(prefixes) == {"absorb:d:"}


@pytest.mark.parametrize(
    ("named", "then"),
    [
        (["acme"], "run --org acme --org globex until it lands"),
        (
            ["acme", "beta"],
            "run --org acme --org globex until it lands, then bring the others with --org beta",
        ),
    ],
)
def test_a_pass_of_some_orgs_names_an_absorb_of_some_of_them_begun_under_another_record(
    monkeypatch: pytest.MonkeyPatch, named: list[str], then: str
) -> None:
    """Under the ClickHouse authority a pass of acme, once a pass of acme and globex began
    their record, would copy acme again, and its first pass would refuse acme's copied rows
    as held here toward a merge, whose rows the begun absorb's next pass deletes: it names
    that absorb to finish, and the orgs that come by their own --org."""
    begun = {
        "absorb:d:acme,globex": {cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "globex"]), 2, 0)}
    }
    held = ("acme", "beta", "globex", "zeta")
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked(None, held))
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: begun.get(key, {}))
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, db, prefix: {
            k: cc.recorded_orgs(v) for k, v in begun.items() if k.startswith(prefix)
        },
    )
    monkeypatch.setattr(ia, "_move_row", lambda client, db, key, role: None)
    monkeypatch.setattr(ia, "_target_checks", lambda *a, **k: pytest.fail("ran the first pass"))
    request = ia.Request(clickhouse="http://source:8123", orgs=named, dry_run=True)
    with pytest.raises(ia.AbsorbRefused) as refused:
        ia.absorb(request, say=lambda line: None)
    assert str(refused.value) == (
        f"an absorb of acme, globex from x was begun here, which this pass would copy again: {then}"
    )


def test_an_org_the_source_does_not_hold_refuses_before_the_landed_record_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typo would key a record no absorb of every org finds: `absorb` refuses it before it
    reads this deployment's record of an earlier landing."""

    def unheld(*args: Any) -> None:
        raise ia.AbsorbRefused("unheld")

    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked())
    monkeypatch.setattr(cc, "recorded", lambda client, db, absorb_id: {})
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: {})
    monkeypatch.setattr(ia, "_refuse_unheld", unheld)
    monkeypatch.setattr(ia, "_move_row", lambda *args: pytest.fail("read the landed record"))
    request = ia.Request(clickhouse="http://source:8123", orgs=["acmee"], dry_run=True)
    with pytest.raises(ia.AbsorbRefused, match="unheld"):
        ia.absorb(request, say=lambda line: None)


@pytest.mark.parametrize("postgres", [False, True])
def test_every_pass_refuses_a_person_the_source_revoked_outright(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Each side's revocations are read from its authority: the two Postgres under the
    Postgres authority, the two ClickHouse with ClickHouse alone."""
    from server.cli import absorb_revocations

    class Side:
        def revocation_refusal(self, orgs: list[str]) -> str:
            return "revoked on the source's Postgres"

    def ch_refusal(*args: Any, new_org: str) -> str:
        assert not new_org
        assert not postgres, "read the two Postgres"
        return "revoked on the source's ClickHouse"

    for name in ("_target_checks", "_refuse_begun_elsewhere", "_refuse_custom_retention"):
        monkeypatch.setattr(ia, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(absorb_revocations, "ch_refusal", ch_refusal)
    request = ia.Request(clickhouse="http://source:8123", dry_run=True)
    checked = _checked(Side() if postgres else None)
    store = "Postgres" if postgres else "ClickHouse"
    with pytest.raises(ia.AbsorbRefused, match=f"revoked on the source's {store}"):
        ia._preflight(request, checked, ["acme"], {}, False, lambda line: None, own="")


def test_a_rollback_deletes_the_absorbs_records_as_each_authority_stores_them() -> None:
    """The statements a rollback runs name the ledger's kind column and, under the Postgres
    authority, the job a transfer is, whose payload holds that column."""
    ch = "DELETE FROM loom.instance_transfers WHERE kind = 'absorb'"
    pg = (
        f"DELETE FROM loom.jobs WHERE kind = '{transfer_jobs.KIND}' AND payload->>'kind' = 'absorb'"
    )
    for page in ("operations/upgrades.md", "architecture/rolling-upgrades.md"):
        text = (REPO_ROOT / "docs" / page).read_text()
        assert ch in text and pg in text, page
    assert "kind" in pg_transfers.FIELDS and "absorb" in get_args(TransferKind)


@pytest.mark.parametrize(
    ("given", "kept", "password"),
    [
        ("https://loom:s3cret@ch.team-a:8443/loom", URL, "s3cret"),
        ("http://ch.local", "http://ch.local", ""),
        ("https://us%40er:p%2Fw@h/db", "https://us%40er@h/db", "p/w"),
        # `urlsplit` leaves the password encoded: one decode, so a `%41` in it stays.
        ("https://loom:p%2541@h", "https://loom@h", "p%41"),
        ("https://[::1]:8443/loom", "https://[::1]:8443/loom", ""),
    ],
)
def test_a_clickhouse_address_keeps_no_password(given: str, kept: str, password: str) -> None:
    assert absorb_source.clickhouse(given) == (kept, password)


def test_a_postgres_address_keeps_no_password() -> None:
    assert absorb_source.postgres("postgresql://loom:pw@pg.team-a:5432/loom") == (
        "postgresql://loom@pg.team-a:5432/loom",
        "pw",
    )


def test_a_postgres_address_keeps_the_tls_parameters_a_managed_postgres_asks_for() -> None:
    dsn = "postgres://loom:pw@pg.cloud:5432/loom?sslmode=verify-full&sslrootcert=/etc/ca.pem"
    assert absorb_source.postgres(dsn) == (
        "postgres://loom@pg.cloud:5432/loom?sslmode=verify-full&sslrootcert=/etc/ca.pem",
        "pw",
    )


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ("postgres://loom@h/loom?password=pw", "holds only sslmode and sslrootcert, not password"),
        ("postgres://loom@h/loom?sslmode=require&sslkey=/k", "not sslkey"),
        ("postgres://loom@h/loom?sslmode=strict", "sslmode one of"),
        ("postgres://loom@h/loom?sslmode=require&sslmode=disable", "each parameter once"),
        ("postgres://loom@h/loom#frag", "with no fragment"),
    ],
)
def test_a_postgres_address_with_any_other_parameter_is_refused(given: str, why: str) -> None:
    with pytest.raises(absorb_source.BadAddress, match=re.escape(why)):
        absorb_source.postgres(given)


@pytest.mark.parametrize(
    ("parse", "given"),
    [
        # The driver tries each host of a list in turn, the first unchecked by the gate.
        (absorb_source.postgres, "postgres://loom:pw@attacker.example,pg.team-a.example/loom"),
        (absorb_source.postgres, "postgres://loom@pg.team-a.example,attacker.example:5432/db"),
        (absorb_source.clickhouse, "https://ch.team-a.example,attacker.example:8443/loom"),
        # It reads a percent escape in the host: `%2F` opens a local socket.
        (absorb_source.postgres, "postgres://loom@%2Ftmp%2Fpg.team-a.example/loom"),
        (absorb_source.postgres, "postgres://loom@[fe80::1%25eth0]/loom"),
        (absorb_source.clickhouse, "https://ch%2Eteam-a.example/loom"),
    ],
)
def test_an_address_naming_other_than_one_host_is_refused(
    parse: Callable[[str], tuple[str, str]], given: str
) -> None:
    with pytest.raises(absorb_source.BadAddress, match="naming one host"):
        parse(given)


@pytest.mark.parametrize(
    "given",
    [
        "ftp://h",
        "ch.team-a:8443",
        "https://h/loom?password=x",
        "https://h:port/loom",
        "https://[::1:8443/loom",
    ],
)
def test_a_clickhouse_address_of_another_shape_is_refused(given: str) -> None:
    with pytest.raises(absorb_source.BadAddress, match="ClickHouse URL reads"):
        absorb_source.clickhouse(given)


async def test_an_absorb_is_queued_with_its_credentials_sealed_and_never_shown(
    fleet: _Store,
) -> None:
    t = await h.handle_absorb(
        InstanceAbsorbInput(
            from_clickhouse="https://loom:pw-in-url@ch.team-a:8443/loom",
            clickhouse_password="ignored-for-the-url's",
            orgs=["globex", "globex"],
            source_secret="team-root",
            live=True,
        )
    )
    assert (t.kind, t.status, t.orgs, t.apply) == ("absorb", "queued", ["globex"], False)
    assert t.source == AbsorbSource(clickhouse=URL, postgres="", live=True)
    row = fleet.rows[t.id]
    for shown in (json.dumps(t.model_dump(mode="json")), row["source"]):
        assert "pw-in-url" not in shown and "team-root" not in shown
    assert json.loads(unseal(absorb_source.SEALED_PURPOSE, row["sealed"])) == {
        "clickhouse": "pw-in-url",
        "postgres": "",
        "source_root": "team-root",
    }
    # An erasure of the org finds the absorb, and ends it, by the org index.
    assert ("globex", t.id) in fleet.orgs
    listed = await h.handle_list(TransferListInput())
    assert [x.id for x in listed.transfers] == [t.id]
    assert "sealed" not in listed.transfers[0].model_dump()


async def test_an_absorb_is_a_platform_admins_alone(fleet: _Store) -> None:
    with (
        acting_as(principal(Role.ORG_ADMIN, org="ops", namespaces=())),
        pytest.raises(AuthInsufficientError, match="wields platform_admin"),
    ):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL))
    assert fleet.rows == {}


async def test_no_absorb_is_queued_while_a_replica_predates_its_columns(ledger: _Store) -> None:  # noqa: F811
    with pytest.raises(OverloadedError, match="rollout"):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL))
    assert ledger.rows == {}


async def test_an_absorb_names_the_store_each_authority_reads_its_live_memory_from(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    with pytest.raises(ValidationError, match="name the source's Postgres"):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    with pytest.raises(ValidationError, match="from_postgres: the source runs on ClickHouse and"):
        await h.handle_absorb(
            InstanceAbsorbInput(from_clickhouse=URL, from_postgres="postgres://pg/loom")
        )
    with pytest.raises(ValidationError, match="ClickHouse URL reads"):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse="ftp://h"))
    monkeypatch.setattr(settings, "storage", "chdb")
    with pytest.raises(ValidationError, match="loom lite --move"):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL))
    # A directory other than the default is named, so the move runs on the one serving.
    monkeypatch.setattr(settings, "chdb_path", "/data/team-lite")
    with pytest.raises(
        ValidationError,
        match=r"\(`clickhouse-loom-lite --move --path /data/team-lite --to-clickhouse URL`",
    ):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL))
    # An absorb of a source's Postgres lands under the Postgres authority, so Lite names
    # the move to it.
    with pytest.raises(
        ValidationError, match=r"--path /data/team-lite --to-clickhouse URL --to-postgres DSN`"
    ):
        await h.handle_absorb(
            InstanceAbsorbInput(from_clickhouse=URL, from_postgres="postgres://pg/loom")
        )
    for postgres, to in ((None, "URL`"), ("postgres://pg/loom", "URL --to-postgres DSN`")):
        with pytest.raises(ia.AbsorbRefused, match=f"--path /data/team-lite --to-clickhouse {to}"):
            ia._refuse_this_deployment(ia.Request(clickhouse=URL, postgres=postgres))
    assert fleet.rows == {}


async def test_the_worker_runs_the_engine_as_asked_and_keeps_no_credentials_once_done(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    announced: list[list[str]] = []

    def absorb(request: ia.Request, say: Any, stop: Any) -> ia.Outcome:
        seen["request"] = request
        say("absorb globex from ClickHouse https://loom@ch.team-a:8443/loom")
        say("✓ copied 12 rows of globex")
        assert not stop()
        return ia.Outcome(["globex"], rows=12, landed=True)

    async def announce(orgs: list[str]) -> None:
        announced.append(orgs)

    monkeypatch.setattr(ia, "absorb", absorb)
    monkeypatch.setattr(ia, "announce", announce)
    t = await h.handle_absorb(
        InstanceAbsorbInput(
            from_clickhouse=URL, clickhouse_password="pw", orgs=["globex"], apply=True
        )
    )
    assert await _pass() == 1
    assert seen["request"] == ia.Request(
        clickhouse=URL,
        clickhouse_password="pw",
        postgres=None,
        postgres_password=None,
        orgs=("globex",),
        source_root=None,
        live=False,
        dry_run=False,
        actor=t.requested_by,
    )
    done = await h.handle_get(TransferGetInput(transfer_id=t.id))
    assert (done.status, done.attempts, done.error) == ("done", 1, "")
    assert done.result == {
        "lines": [
            "absorb globex from ClickHouse https://loom@ch.team-a:8443/loom",
            "✓ copied 12 rows of globex",
        ],
        "rows": 12,
        "landed": True,
        "owed": {},
    }
    row = fleet.rows[t.id]
    # No credentials stay, in this version or an older one; the orgs' caches were told.
    assert row["sealed"] == "" and fleet.pruned[t.id] == row["version"]
    assert announced == [["globex"]]


async def test_an_abandon_is_queued_for_an_absorb_begun_here_and_run_with_no_credential(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`abandon` names an absorb `deployment.status` lists, with no source field: the
    transfer carries its claimed orgs, for an erasure to find, and the worker runs the
    abandon with no sealed credential."""

    async def begun(ch: Any) -> list[absorbs_here.Unlanded]:
        return [absorbs_here.Unlanded("absorb:d:*", ("acme", "globex"), "")]

    monkeypatch.setattr(absorbs_here, "begun", begun)
    for given in ({"from_clickhouse": URL}, {"orgs": ["acme"]}, {"live": True}):
        with pytest.raises(ValidationError, match="abandon names an absorb begun here alone"):
            await h.handle_absorb(InstanceAbsorbInput(abandon="absorb:d:*", **given))
    with pytest.raises(ValidationError, match="no absorb 'absorb:d:acme' is begun here"):
        await h.handle_absorb(InstanceAbsorbInput(abandon="absorb:d:acme"))
    with pytest.raises(ValidationError, match="from_clickhouse: name the source's ClickHouse"):
        await h.handle_absorb(InstanceAbsorbInput())
    ran: list[tuple[str, bool]] = []

    def abandon(key: str, *, dry_run: bool, say: Any) -> ia.Outcome:
        ran.append((key, dry_run))
        say("✓ abandoned")
        return ia.Outcome(["acme", "globex"])

    monkeypatch.setattr(ia, "abandon", abandon)
    monkeypatch.setattr(ia, "absorb", lambda *a, **k: pytest.fail("ran a pass"))
    t = await h.handle_absorb(InstanceAbsorbInput(abandon="absorb:d:*", apply=True))
    assert (t.kind, t.orgs, t.apply) == ("absorb", ["acme", "globex"], True)
    assert t.source == AbsorbSource(clickhouse="", postgres="", live=False, abandon="absorb:d:*")
    assert fleet.rows[t.id]["sealed"] == ""
    assert {("acme", t.id), ("globex", t.id)} <= set(fleet.orgs)
    assert await _pass() == 1
    assert ran == [("absorb:d:*", False)]
    done = await h.handle_get(TransferGetInput(transfer_id=t.id))
    assert (done.status, done.error) == ("done", "")
    assert done.result == {"lines": ["✓ abandoned"], "rows": 0, "landed": False, "owed": {}}
    assert await _pass() == 0


async def test_a_pass_or_abandon_that_applies_runs_alone_and_a_plan_beside_one(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker runs a pass or an abandon that applies holding the absorb lease
    (`instance_absorb.ABSORB_LEASE`), its thread finding the loop that holds it; while a CLI
    run or another replica's worker holds it, the run is refused, as two requests on two
    replicas may both pass the queue's check. A plan takes no lease, and runs beside one."""
    from server.core import leases

    async def begun(ch: Any) -> list[absorbs_here.Unlanded]:
        return [absorbs_here.Unlanded("absorb:d:*", ("acme",), "")]

    taken: list[str] = []
    take = leases.take

    async def taking(name: str, **options: Any) -> Any:
        taken.append(name)
        return await take(name, **options)

    ran: list[tuple[str, bool]] = []

    def absorb(request: ia.Request, say: Any, stop: Any) -> ia.Outcome:
        ran.append(("pass", request.dry_run))
        return ia.Outcome(["acme"])

    def abandon(key: str, *, dry_run: bool, say: Any) -> ia.Outcome:
        ran.append(("abandon", dry_run))
        runner = ia._RUNNER.get()
        recorded.append((dry_run, runner is not None and runner[0].is_running()))
        return ia.Outcome(["acme"])

    recorded: list[tuple[bool, bool]] = []
    monkeypatch.setattr(absorbs_here, "begun", begun)
    monkeypatch.setattr(leases, "take", taking)
    monkeypatch.setattr(ia, "absorb", absorb)
    monkeypatch.setattr(ia, "abandon", abandon)
    fleet.held.add(ia.ABSORB_LEASE)
    queued = [
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["acme"])),
        await h.handle_absorb(InstanceAbsorbInput(abandon="absorb:d:*")),
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["acme"], apply=True)),
    ]
    assert [await _pass() for _ in range(4)] == [1, 1, 1, 0]
    assert sorted(ran) == [("abandon", True), ("pass", True)]
    assert taken.count(ia.ABSORB_LEASE) == 1
    plan, plan_abandon, refused = [
        await h.handle_get(TransferGetInput(transfer_id=t.id)) for t in queued
    ]
    assert plan.status == plan_abandon.status == "done"
    assert (refused.status, refused.error) == (
        "failed",
        "another absorb pass or abandon runs in this deployment: run this once it ends",
    )
    fleet.held.clear()
    ran.clear()
    t = await h.handle_absorb(InstanceAbsorbInput(abandon="absorb:d:*", apply=True))
    assert await _pass() == 1
    assert ran == [("abandon", False)] and taken.count(ia.ABSORB_LEASE) == 2
    assert recorded == [(True, False), (False, True)]
    assert (await h.handle_get(TransferGetInput(transfer_id=t.id))).status == "done"


async def test_one_absorb_pass_or_abandon_that_applies_is_queued_at_a_time(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each replica's worker runs a transfer of its own, and one absorb pass or abandon
    applies at a time here: one that applies, asked for while another is queued or running,
    is refused with a 409 until it ends. A plan reads only, and is neither refused nor
    counted."""

    async def begun(ch: Any) -> list[absorbs_here.Unlanded]:
        return [absorbs_here.Unlanded("absorb:d:*", ("acme",), "")]

    monkeypatch.setattr(absorbs_here, "begun", begun)
    a_pass = InstanceAbsorbInput(from_clickhouse=URL, apply=True)
    abandon = InstanceAbsorbInput(abandon="absorb:d:*", apply=True)
    plans = (InstanceAbsorbInput(from_clickhouse=URL), InstanceAbsorbInput(abandon="absorb:d:*"))
    for plan in plans:
        await h.handle_absorb(plan)
    first = await h.handle_absorb(a_pass)
    for status in ("queued", "running"):
        fleet.rows[first.id]["status"] = status
        for plan in plans:
            await h.handle_absorb(plan)
        for second, then in ((a_pass, "queue the pass"), (abandon, "abandon")):
            with pytest.raises(PreconditionFailedError) as refused:
                await h.handle_absorb(second)
            assert str(refused.value.message) == (
                f"an absorb pass is queued or running here (transfer {first.id}): {then} "
                "once it ends"
            )
    fleet.rows[first.id]["status"] = "done"
    queued = await h.handle_absorb(abandon)
    for second, then in ((a_pass, "queue the pass"), (abandon, "abandon")):
        with pytest.raises(PreconditionFailedError) as refused:
            await h.handle_absorb(second)
        assert str(refused.value.message) == (
            f"the abandon of an absorb is queued or running here (transfer {queued.id}): "
            f"{then} once it ends"
        )
    fleet.rows[queued.id]["status"] = "failed"
    await h.handle_absorb(a_pass)


async def test_every_org_of_the_source_is_named_before_a_row_of_it_lands(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    named: list[set[tuple[str, str]]] = []
    asked: list[tuple[str, ...]] = []

    def absorb(request: ia.Request, say: Any, stop: Any) -> ia.Outcome:
        named.append(set(fleet.orgs))
        asked.append(request.orgs)
        # The engine reads the source's orgs again: one took on since is brought too.
        return ia.Outcome(["acme", "globex", "hooli"], rows=1)

    monkeypatch.setattr(ia, "source_orgs", lambda request: ["acme", "globex"])
    monkeypatch.setattr(ia, "absorb", absorb)
    t = await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, live=True, apply=True))
    assert fleet.orgs == set()
    await _pass()
    assert named == [{("acme", t.id), ("globex", t.id)}]
    # Every org the source holds stays one absorb across its passes: the request names none.
    assert asked == [()]
    assert fleet.orgs == {("acme", t.id), ("globex", t.id), ("hooli", t.id)}
    assert fleet.rows[t.id]["orgs"] == ["acme", "globex", "hooli"]


@pytest.mark.parametrize("named", [["acme", "globex"], []])
async def test_a_pass_that_only_deletes_copies_saves_and_indexes_the_orgs_it_deleted(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch, named: list[str]
) -> None:
    """A pass none of whose orgs the source holds now deletes what earlier passes copied of
    acme (`_drop_left`): its row names acme, and the org index finds it by acme, an erasure
    of acme included, also on a run of every org, of which the source then holds none."""
    monkeypatch.setattr(ia, "source_orgs", lambda request: [])
    monkeypatch.setattr(ia, "absorb", lambda request, say, stop: ia.Outcome(["acme"]))
    t = await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=named, apply=True))
    await _pass()
    assert fleet.rows[t.id]["status"] == "done"
    assert fleet.rows[t.id]["orgs"] == ["acme"]
    assert ("acme", t.id) in fleet.orgs


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_scan_takes_an_absorb_of_an_org_held_back_here_for_its_check() -> None:
    """An org held back here (suspended) holds back an export of it, never an absorb:
    the absorb's own check refuses an org held here in any state
    (`instance_jobs._checked_orgs`), which an absorb the scan never took would not reach,
    queued for ever."""
    from server.identity.store import instance_transfers as transfers

    queued = (
        "INSERT INTO loom.instance_transfers (id, kind, status, created_at, expires_at) "
        "VALUES ('e', 'export', 'queued', '2030-01-01 00:00:00', '2100-01-01 00:00:00'), "
        "('a', 'absorb', 'queued', '2030-01-01 00:00:01', '2100-01-01 00:00:00')"
    )
    indexed = (
        "INSERT INTO loom.instance_transfer_orgs (transfer_id, org, expires_at) "
        "VALUES ('e', 'acme', '2100-01-01 00:00:00'), ('a', 'acme', '2100-01-01 00:00:00')"
    )
    local = LocalCH(ddl("instance_transfers"), ddl("instance_transfer_orgs"), queued, indexed)
    idle = datetime(2030, 1, 1)
    for refused, ids in ((["acme"], ["a"]), ([], ["e", "a"])):
        rows = await transfers.open_transfers(
            10,
            idle,
            refused=refused,
            ch=local,  # type: ignore[arg-type]
        )
        assert [r["id"] for r in rows] == ids, refused


async def test_a_refused_absorb_fails_with_its_report_and_keeps_no_credentials(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def absorb(request: ia.Request, say: Any, stop: Any) -> ia.Outcome:
        say("absorb globex from ClickHouse https://loom@ch.team-a:8443/loom")
        raise ia.AbsorbRefused("the source still serves (h1 (blue)): stop every process of it")

    monkeypatch.setattr(ia, "absorb", absorb)
    t = await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["globex"]))
    await _pass()
    row = fleet.rows[t.id]
    assert row["status"] == "failed" and row["sealed"] == ""
    assert row["error"] == "the source still serves (h1 (blue)): stop every process of it"
    assert json.loads(row["result"])["lines"] == [
        "absorb globex from ClickHouse https://loom@ch.team-a:8443/loom"
    ]


async def test_credentials_the_sealing_root_no_longer_opens_fail_the_absorb(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["globex"]))
    monkeypatch.setattr(settings, "sealing_secret", "another-sealing-root-0123456789abcdef")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(ia, "absorb", lambda *a: pytest.fail("the engine ran"))
    await _pass()
    row = fleet.rows[t.id]
    assert row["status"] == "failed" and "do not open" in row["error"]
    assert row["sealed"] == ""


async def test_the_source_s_hosts_pass_the_outbound_host_gate(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In enforce mode the handler refuses a source host the allowlist does not admit, and
    the worker checks again before it connects, for an allowlist changed since the absorb
    was queued. In report mode the worker alone tells the host, once."""
    from server.core import hosts

    told: list[tuple[str, str]] = []
    monkeypatch.setattr(hosts, "_observers", [lambda host, who, mode: told.append((host, mode))])
    hosts._allow_cache.clear()
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "")
    with pytest.raises(ValidationError, match="^from_clickhouse: ch.team-a is not on the outbound"):
        await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["globex"]))
    assert fleet.rows == {}
    pg_dsn = "postgres://loom@pg.team-a:5432/loom"
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "ch.team-a")
    assert h.absorb_egress_refusal(URL, pg_dsn).startswith("from_postgres: pg.team-a is not on")
    assert h.absorb_egress_refusal(URL, None) == ""
    t = await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["globex"]))
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "")
    monkeypatch.setattr(ia, "absorb", lambda *a: pytest.fail("the engine ran"))
    await _pass()
    row = fleet.rows[t.id]
    assert row["status"] == "failed" and row["sealed"] == ""
    assert row["error"].startswith("from_clickhouse: ch.team-a is not on the outbound")
    told.clear()
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    monkeypatch.setattr(ia, "absorb", lambda request, say, stop: ia.Outcome(["globex"]))
    t = await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["globex"]))
    assert told == []
    await _pass()
    assert fleet.rows[t.id]["status"] == "done"
    assert told == [("ch.team-a", "report")]


async def test_a_running_absorb_saves_its_report_as_it_goes(
    fleet: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance_jobs, "_PROGRESS_S", 0.01)
    saved: list[str] = []

    def absorb(request: ia.Request, say: Any, stop: Any) -> ia.Outcome:
        say("  ✓ memory: 3 rows, 1 partition(s) copied")
        (tid,) = fleet.rows
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = fleet.rows[tid]
            if row["status"] == "running" and "memory: 3 rows" in row["result"]:
                saved.append(row["result"])
                break
            time.sleep(0.01)
        return ia.Outcome(["globex"], rows=3)

    monkeypatch.setattr(ia, "absorb", absorb)
    await h.handle_absorb(InstanceAbsorbInput(from_clickhouse=URL, orgs=["globex"], apply=True))
    await _pass()
    assert [json.loads(s) for s in saved] == [
        {"lines": ["  ✓ memory: 3 rows, 1 partition(s) copied"]}
    ]


async def test_a_pass_cut_off_stops_the_copy_and_waits_for_its_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, ended = threading.Event(), threading.Event()

    class Run:
        async def progress(self, row: dict[str, Any], changes: dict[str, Any]) -> None:
            pass

    def work(stop: Any) -> str:
        started.set()
        while not stop():
            time.sleep(0.01)
        ended.set()
        return "stopped"

    async def give_rows_back(say: Any) -> None:
        pytest.fail("rows given back")

    monkeypatch.setattr(ia, "give_rows_back", give_rows_back)
    row = {"id": "t", "apply": True}
    task = asyncio.ensure_future(instance_jobs._saving(row, Run(), [], work))  # type: ignore[arg-type]
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The claim is let go only once the thread stopped copying, and a wait cut off writes
    # nothing more.
    assert ended.is_set()


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("kind", ["pass", "abandon"])
async def test_a_worker_run_that_applies_gives_rows_back_under_the_lease_once_it_ended(
    monkeypatch: pytest.MonkeyPatch, kind: str, apply: bool, fails: bool
) -> None:
    """A worker's pass or abandon that applies gives the configured orgs their directory row
    back once it ended, done or failed, still holding `ABSORB_LEASE`
    (`instance_absorb.give_rows_back`), and the transfer's result holds the line that names
    them: a pass that fails may have deleted an org's row. A dry run gives none back."""
    from server.core import secrets_at_rest

    held: list[bool] = []
    events: list[tuple[str, bool]] = []

    @contextlib.asynccontextmanager
    async def alone(ch: Any = None) -> Any:
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    def ran(say: Callable[[str], None]) -> ia.Outcome:
        events.append(("ran", bool(held)))
        say("  ran")
        if fails:
            raise ia.AbsorbRefused("the source went away; run it again to resume")
        return ia.Outcome(["acme"])

    async def give_rows_back(say: Callable[[str], None]) -> None:
        events.append(("given back", bool(held)))
        say("  gave acme the directory row a start gives a configured org")

    async def index_orgs(*args: Any) -> None:
        pass

    class Run:
        async def progress(self, row: dict[str, Any], changes: dict[str, Any]) -> None:
            pass

    secrets = {"clickhouse": "pw", "postgres": "", "source_root": ""}
    monkeypatch.setattr(ia, "alone", alone)
    monkeypatch.setattr(ia, "give_rows_back", give_rows_back)
    monkeypatch.setattr(ia, "abandon", lambda key, *, dry_run, say: ran(say))
    monkeypatch.setattr(ia, "absorb", lambda request, say, stop: ran(say))
    monkeypatch.setattr(instance_jobs, "absorb_egress_refusal", lambda ch, pg: "")
    monkeypatch.setattr(secrets_at_rest, "unseal", lambda purpose, sealed: json.dumps(secrets))
    monkeypatch.setattr(transfers_store, "index_orgs", index_orgs)
    source = {"clickhouse": URL, "postgres": "", "live": False, "abandon": ""}
    if kind == "abandon":
        source["abandon"] = "absorb:d:acme"
    row = {
        "id": "t",
        "source": json.dumps(source),
        "sealed": "sealed",
        "orgs": ["acme"],
        "apply": apply,
        "requested_by": "root",
        "expires_at": None,
    }
    done = await instance_jobs._absorb(row, Run())  # type: ignore[arg-type]
    assert done["status"] == ("failed" if fails else "done")
    if fails:
        assert done["error"] == "the source went away; run it again to resume"
    lines = json.loads(done["result"])["lines"]
    if apply:
        assert events == [("ran", True), ("given back", True)]
        assert lines == ["  ran", "  gave acme the directory row a start gives a configured org"]
    else:
        assert (events, lines) == ([("ran", False)], ["  ran"])


@pytest.mark.parametrize("fails", [False, True])
def test_the_copy_closes_both_clients_whether_it_copies_or_refuses(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    opened: list[FakeClient] = []
    monkeypatch.setattr(move_ch, "connect", opening(opened))

    def copy(a: Any, src: Any, dst: Any) -> Any:
        if fails:
            raise move_ch.MoveRefused("the source's tables differ from this deployment's")
        return "report"

    monkeypatch.setattr(cc, "_absorb_all", copy)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:globex", None)
    if fails:
        with pytest.raises(move_ch.MoveRefused):
            cc.absorb_all(a)
    else:
        assert cc.absorb_all(a) == "report"
    assert [c.closed for c in opened] == [True, True]


@pytest.mark.parametrize("fails", [False, True])
def test_a_pass_closes_the_clients_its_checks_opened(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    checked = _checked()
    monkeypatch.setattr(ia, "_checked", lambda request, say: checked)

    def run(c: Any, request: Any, say: Any, stop: Any) -> Any:
        if fails:
            raise ia.AbsorbRefused("an abandon of the absorb began here")
        return "landed"

    monkeypatch.setattr(ia, "_absorb_checked", run)
    request = ia.Request(clickhouse="https://team-a:8443/loom")
    if fails:
        with pytest.raises(ia.AbsorbRefused):
            ia.absorb(request)
    else:
        assert ia.absorb(request) == "landed"
    assert (checked.there[0].closed, checked.here[0].closed) == (True, True)


@pytest.mark.parametrize("fails", [False, True])
def test_a_client_that_fails_to_close_leaves_the_pass_s_answer_reported(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """The worker answers a refusal as a refusal and announces a landed pass: a close's own
    error must not replace either."""

    class Stuck(FakeClient):
        def close(self) -> None:
            raise OSError("the pool could not close")

    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    here = FakeClient()
    checked = ia._Checked(
        (Stuck(), endpoint), (here, endpoint), None, "d", ["acme"], ia._Telemetry("", "")
    )
    monkeypatch.setattr(ia, "_checked", lambda request, say: checked)

    def run(c: Any, request: Any, say: Any, stop: Any) -> Any:
        if fails:
            raise ia.AbsorbRefused("an abandon of the absorb began here")
        return "landed"

    monkeypatch.setattr(ia, "_absorb_checked", run)
    request = ia.Request(clickhouse="https://team-a:8443/loom")
    if fails:
        with pytest.raises(ia.AbsorbRefused, match="abandon"):
            ia.absorb(request)
    else:
        assert ia.absorb(request) == "landed"
    assert here.closed


def test_an_abandon_closes_its_client_when_it_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[FakeClient] = []
    here = move_ch.Endpoint("here", "loom", lambda: None, "server")
    monkeypatch.setattr(ia, "_refuse_lite_or_cell", lambda postgres: False)
    monkeypatch.setattr(ia, "_here", lambda settings: None)
    monkeypatch.setattr(move_ch, "server_endpoint", lambda address: here)
    monkeypatch.setattr(move_ch, "connect", opening(opened))

    def unknown(*args: Any, **kwargs: Any) -> Any:
        raise ia.AbsorbRefused("no absorb absorb:d:acme is begun here and not landed")

    monkeypatch.setattr(ia, "_abandon_on", unknown)
    with pytest.raises(ia.AbsorbRefused):
        ia.abandon("absorb:d:acme")
    assert [c.closed for c in opened] == [True]


def test_the_copy_stops_between_tables_once_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    copied: list[str] = []
    tables = {n: object() for n in ("memory", "tasks", "namespaces")}
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(cc, "org_tables", lambda client, db: tables)
    monkeypatch.setattr(move_ch, "check_columns", lambda source, target, alias: [])
    monkeypatch.setattr(cc, "recorded", lambda client, db, absorb_id: {})
    monkeypatch.setattr(cc, "sealed_columns", dict)
    monkeypatch.setattr(move_ch, "appended_tables", lambda client, db: frozenset())

    class Unit:
        def __init__(self, a: Any, src: Any, dst: Any, st: Any, t: Any, sealed: Any) -> None:
            self.name = next(n for n, v in tables.items() if v is t)

        def absorb(self, done: Any, tr: Any) -> None:
            copied.append(self.name)

    monkeypatch.setattr(cc, "_Unit", Unit)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:globex", None)
    a.progress = lambda line: None
    a.stop = lambda: copied == ["memory"]
    with pytest.raises(cc.Stopped):
        cc.absorb_all(a)
    assert copied == ["memory"]


def test_a_live_pass_holds_back_the_bots_with_the_accounts_and_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bot mints a token from its own row, whose `ns_roles` reach the orgs' namespaces,
    with no org directory entry: copied early, it would reach content still landing. A
    person's verified alias admits them where a list names it, and an org admin row makes
    a sign-in an org admin, so both wait with the accounts too."""
    copied: list[str] = []
    names = (
        "memory",
        cc.BOTS,
        "namespace_grants",
        "org_admins",
        "person_aliases",
        "org_directory",
    )
    tables = {n: object() for n in names}
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(cc, "org_tables", lambda client, db: tables)
    monkeypatch.setattr(move_ch, "check_columns", lambda source, target, alias: [])
    monkeypatch.setattr(cc, "recorded", lambda client, db, absorb_id: {})
    monkeypatch.setattr(cc, "sealed_columns", dict)
    monkeypatch.setattr(move_ch, "appended_tables", lambda client, db: frozenset())
    monkeypatch.setattr(cc, "held_bots", lambda *args: [])
    monkeypatch.setattr(cc, "bot_filter", lambda *args: cc.NO_FILTER)

    class Unit:
        def __init__(self, a: Any, src: Any, dst: Any, st: Any, t: Any, sealed: Any) -> None:
            self.name = next(n for n, v in tables.items() if v is t)

        def absorb(self, done: Any, tr: Any) -> None:
            copied.append(self.name)

    monkeypatch.setattr(cc, "_Unit", Unit)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:globex", None, final=False)
    a.progress = lambda line: None
    cc.absorb_all(a)
    assert copied == ["memory"]
    copied.clear()
    cc.absorb_all(dataclasses.replace(a, final=True))
    assert copied == list(names)


def test_the_last_pass_reads_the_names_other_orgs_bots_hold_once_for_bots_and_revocations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ClickHouse alone, the revocation copy (`commit`) and the bot copy leave out the
    bots of one read of the names other orgs' bots hold here, taken right before both: a
    name another org's bot took between two reads would land its source bot's revocations
    and not the bot, or the other way round."""
    steps: list[Any] = []
    tables = {n: object() for n in ("memory", "service_accounts", cc.BOTS, "namespaces")}
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(cc, "org_tables", lambda client, db: tables)
    monkeypatch.setattr(move_ch, "check_columns", lambda source, target, alias: [])
    monkeypatch.setattr(cc, "recorded", lambda client, db, absorb_id: {})
    monkeypatch.setattr(cc, "sealed_columns", dict)
    monkeypatch.setattr(move_ch, "appended_tables", lambda client, db: frozenset())
    reads = iter([["deployer"], ["taken-since"]])

    def held_bots(client: Any, database: str, orgs: Any) -> list[str]:
        names = next(reads)
        steps.append(("read", names))
        return names

    monkeypatch.setattr(cc, "held_bots", held_bots)

    class Unit:
        def __init__(self, a: Any, src: Any, dst: Any, st: Any, t: Any, sealed: Any) -> None:
            self.a, self.name = a, next(n for n, v in tables.items() if v is t)

        def absorb(self, done: Any, tr: Any) -> None:
            steps.append((self.name, dict(self.a.filters.get(self.name, cc.NO_FILTER)[1])))

    monkeypatch.setattr(cc, "_Unit", Unit)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:globex", None, final=True)
    a.commit = lambda: steps.append(("revocations", list(a.held)))
    a.progress = lambda line: None
    cc.absorb_all(a)
    assert steps == [
        ("memory", {}),
        ("read", ["deployer"]),
        ("revocations", ["deployer"]),
        (cc.BOTS, {"held_bots": ["deployer"]}),
        ("service_accounts", {}),
        ("namespaces", {}),
    ]


def test_a_job_written_before_the_absorb_columns_reads_them_empty() -> None:
    """A build N-1 serving beside this one queues jobs whose payload has no absorb fields."""
    row = {f: "" for f in pg_transfers.FIELDS if f not in ("source", "sealed")}
    for f in ("created_at", "updated_at", "expires_at"):
        row[f] = "2026-01-02T03:04:05+00:00"
    got = pg_transfers._row(uuid.uuid4(), row)
    assert (got["source"], got["sealed"]) == ("", "")


async def test_an_absorb_naming_an_org_suspended_here_runs_to_its_own_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import org_registry

    async def refused() -> list[str]:
        return ["globex"]  # a leftover of the name, suspended here

    monkeypatch.setattr(org_registry, "work_refused", refused)
    row = {"kind": "absorb", "orgs": ["globex"]}
    # Not held back: the pass runs and its check refuses the org this deployment holds.
    assert await instance_jobs._checked_orgs(row) == (None, [])
    with pytest.raises(instance_jobs._OrgWaits):
        await instance_jobs._checked_orgs({"kind": "export", "orgs": ["globex"]})


async def test_an_absorb_waits_while_the_cell_gate_is_shut(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import org_registry

    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    with pytest.raises(instance_jobs._OrgWaits):
        await instance_jobs._checked_orgs({"kind": "absorb", "orgs": ["globex"]})


def _resumed_preflight(
    monkeypatch: pytest.MonkeyPatch,
    held_here: set[str],
    begun: dict[str, list[str]],
    moved: set[str] | frozenset[str] = frozenset(),
) -> list[list[str]]:
    """`_preflight`'s checks of this deployment over a ClickHouse holding `held_here` and the
    absorbs `begun` here, those keyed in `moved` landed; the orgs each read of the orgs held
    here asked for."""
    asked: list[list[str]] = []

    def held_orgs(client: Any, database: str, orgs: list[str]) -> dict[str, int]:
        asked.append(list(orgs))
        return {o: 1 for o in orgs if o in held_here}

    monkeypatch.setattr(cc, "held_orgs", held_orgs)
    monkeypatch.setattr(cc, "held_rows", lambda client, database, orgs, but_started=False: {})
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, database, prefix: {k: v for k, v in begun.items() if k.startswith(prefix)},
    )
    monkeypatch.setattr(
        absorbs_here,
        "unlanded_in",
        lambda client, database: [
            absorbs_here.Unlanded(k, tuple(v), "http://team-b:8123/loom")
            for k, v in begun.items()
            if k not in moved
        ],
    )
    monkeypatch.setattr(ia, "_landed", lambda dst, database, key: key in moved)
    monkeypatch.setattr(ia, "_move_row", lambda client, database, key, role: None)
    for name in ("_refuse_custom_retention", "_refuse_unrevoked", "_check_bucket_objects"):
        monkeypatch.setattr(ia, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(ia, "_bucket_objects", lambda *args, **kwargs: {})
    monkeypatch.setattr(ia, "_serving", lambda src, database: [])
    monkeypatch.setattr(ia, "_plan", lambda *args, **kw: None)
    return asked


def test_a_resumed_pass_checks_an_org_the_source_took_on_since_as_new_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sandbox is served here, and the source created its own sandbox between passes of an
    absorb of every org it holds. The next pass checks sandbox as a first pass checks its
    orgs and refuses, before the record names it and a unit deletes its rows here as the
    absorb's own; acme, which the record holds, is not checked again."""
    done = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)}
    request = ia.Request(clickhouse="http://source:8123", live=True)
    asked = _resumed_preflight(monkeypatch, {"sandbox"}, {"absorb:d:*": ["acme"]})
    with pytest.raises(ia.AbsorbRefused, match="this deployment already holds sandbox") as refused:
        ia._preflight(
            request, _checked(), ["acme", "sandbox"], done, False, lambda line: None, own=""
        )
    assert "memory history, conversations and tasks stay on the source" in str(refused.value)
    assert asked == [["sandbox"]]
    asked.clear()
    assert (
        ia._preflight(request, _checked(), ["acme"], done, False, lambda line: None, own="") == {}
    )
    assert asked == []
    # One another absorb of the source began here, and copied rows of, is refused as on a
    # first pass: toward that absorb, not toward a merge its next pass would delete.
    _resumed_preflight(
        monkeypatch, {"sandbox"}, {"absorb:d:*": ["acme"], "absorb:d:sandbox": ["sandbox"]}
    )
    with pytest.raises(ia.AbsorbRefused, match="an absorb of sandbox from x was begun here"):
        ia._preflight(
            request, _checked(), ["acme", "sandbox"], done, False, lambda line: None, own=""
        )


def test_once_the_postgres_copy_committed_an_org_the_source_took_on_is_refused_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The absorb's Postgres copy committed, so acme is served here, and the source took
    on sandbox since. The pass is refused before any check of sandbox, whose refusals
    advise an abandon, which the committed copy refuses; the same orgs pass on."""
    done = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)}
    request = ia.Request(clickhouse="http://source:8123", live=True)
    asked = _resumed_preflight(monkeypatch, {"sandbox"}, {"absorb:d:*": ["acme"]})
    with pytest.raises(ia.AbsorbRefused) as refused:
        ia._preflight(
            request, _checked(), ["acme", "sandbox"], done, True, lambda line: None, own=""
        )
    assert str(refused.value) == (
        "this absorb's Postgres copy brought acme, and the source holds acme, sandbox now. "
        "The orgs have been served here since that copy, so neither side is overwritten: "
        "keep the source stopped from the last pass on"
    )
    assert asked == []
    assert ia._preflight(request, _checked(), ["acme"], done, True, lambda line: None, own="") == {}


@pytest.mark.parametrize("resuming", [False, True])
def test_an_org_another_deployment_s_absorb_names_here_waits_until_that_absorb_lands(
    monkeypatch: pytest.MonkeyPatch, resuming: bool
) -> None:
    """Two deployments each hold an org named sandbox. The absorb from d2 recorded sandbox
    here and has not landed: until it lands each of its passes deletes sandbox's rows here
    as its own copies, so a pass from d that brings sandbox, first or resumed, is refused,
    before the rows held here, whose refusal advises a merge that absorb would delete. The
    refusal names d2's source and every org its absorbs name, and leads with a merge under
    other names; on a resumed pass, whose orgs the source took on since its first, with
    their deletion on the source, as the next pass of `*` takes every org the source holds.
    Once it landed, sandbox is checked as any org new here."""
    done = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)} if resuming else {}
    other, more = "absorb:d2:sandbox,zeta", "absorb:d2:beta"
    begun = {"absorb:d:*": ["acme"], other: ["sandbox", "zeta"], more: ["beta"]}
    asked = _resumed_preflight(monkeypatch, {"sandbox"}, begun)
    request = ia.Request(clickhouse="http://source:8123", live=True)
    brought = ["acme", "beta", "sandbox"]
    with pytest.raises(ia.AbsorbRefused) as refused:
        ia._preflight(request, _checked(), brought, done, False, lambda line: None, own="")
    merge = (
        "`loom instance merge --from-env <the source's settings file> --org beta=<another "
        "name> --org sandbox=<another name>`"
    )
    advice = (
        f"The source took these on since this absorb began: bring them under other names "
        f"with {merge} or, once that absorb landed, into its orgs. Then on the source "
        "suspend each with org.update, delete it with org.delete, immediate and with a "
        "reason, and run this absorb again once org.get reads it deleted"
        if resuming
        else f"Bring these under other names with {merge}, and the others with --org; to add "
        "them to that absorb's orgs instead, let it land first"
    )
    assert str(refused.value) == (
        "an absorb begun here and not landed names beta, sandbox from deployment d2 "
        "(http://team-b:8123/loom): each of its passes deletes the rows of its orgs here as "
        f"its own copies. {advice}"
    )
    assert asked == []
    _resumed_preflight(monkeypatch, {"sandbox"}, begun, moved={other, more})
    with pytest.raises(ia.AbsorbRefused, match="this deployment already holds sandbox"):
        ia._preflight(request, _checked(), brought, done, False, lambda line: None, own="")
    # An org of the same deployment's absorb is that absorb's, never another deployment's.
    asked = _resumed_preflight(monkeypatch, set(), {"absorb:d:*": ["acme"]})
    assert ia._preflight(request, _checked(), ["acme"], {}, False, lambda line: None, own="") == {}
    assert asked == [["acme"]]


@pytest.mark.parametrize("resuming", [False, True])
def test_under_the_postgres_authority_the_refusal_merges_every_org_of_the_source(
    monkeypatch: pytest.MonkeyPatch, resuming: bool
) -> None:
    """An absorb under the Postgres authority brings every org its source holds, and that
    source, with no org directory, lets none go: before the first pass the orgs come by a
    merge of every org, and once the absorb began, an org the source took on since whose
    name another deployment's absorb brings keeps it from landing."""
    _resumed_preflight(monkeypatch, set(), {"absorb:d2:sandbox": ["sandbox"]})
    with pytest.raises(ia.AbsorbRefused) as refused:
        ia._refuse_begun_elsewhere(
            _checked(object()), ["acme", "sandbox"], resuming=resuming, own="absorb:d:*"
        )
    advice = (
        "The source took these on since this absorb began, and under the Postgres authority "
        "an absorb brings every org its source holds, which that source cannot let go: this "
        "absorb cannot land while the source holds them. Abandon it with `loom instance "
        "absorb --abandon 'absorb:d:*' --apply`, which deletes what it copied here, and merge "
        "the source's orgs with `loom instance merge` instead"
        if resuming
        else "Under the Postgres authority an absorb brings every org its source holds, which "
        "that source cannot let go: merge the source's orgs instead, these with `loom "
        "instance merge --from-env <the source's settings file> --org sandbox=<another "
        "name>` or, once that absorb landed, into its orgs, and each of the others with an "
        "--org"
    )
    assert str(refused.value) == (
        "an absorb begun here and not landed names sandbox from deployment d2 "
        "(http://team-b:8123/loom): each of its passes deletes the rows of its orgs here as "
        f"its own copies. {advice}"
    )


class _Records:
    """This deployment's absorb records, key -> orgs, as the absorb writes, deletes and
    reads them: the orgs each claims (`claims`), which other absorbs read, and those whose
    checks passed (`orgs`); every absorb not landed. `dropped` lists the orgs of each
    deletion of a start's directory rows, of which those in `start_rows` held one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.orgs: dict[str, list[str]] = {}
        self.claims: dict[str, list[str]] = {}
        self.dropped: list[list[str]] = []
        self.start_rows: set[str] = set()
        monkeypatch.setattr(cc, "drop_started", self.drop_started)
        monkeypatch.setattr(cc, "record_orgs", self.record)
        monkeypatch.setattr(cc, "claim_orgs", self.claim)
        monkeypatch.setattr(cc, "forget_claim", lambda dst, database, key: self.claims.pop(key))
        monkeypatch.setattr(cc, "recorded", self.recorded)
        monkeypatch.setattr(
            cc,
            "begun_absorbs",
            lambda client, database, prefix: {
                k: v for k, v in self.claims.items() if k.startswith(prefix)
            },
        )
        monkeypatch.setattr(
            absorbs_here,
            "unlanded_in",
            lambda client, database: [
                absorbs_here.Unlanded(k, tuple(v), "http://team-b:8123/loom")
                for k, v in self.claims.items()
            ],
        )
        monkeypatch.setattr(ia, "_landed", lambda dst, database, key: False)

    def begin(self, key: str, orgs: list[str]) -> None:
        """An absorb whose checks of `orgs` passed: its claim and its record."""
        self.claims[key] = self.orgs[key] = sorted(orgs)

    def drop_started(self, dst: Any, database: str, orgs: list[str]) -> list[str]:
        assert not set(orgs) & {o for named in self.orgs.values() for o in named}
        self.dropped.append(list(orgs))
        return sorted(self.start_rows & set(orgs))

    def record(self, dst: Any, database: str, key: str, orgs: Any) -> None:
        self.orgs[key] = sorted(set(orgs))

    def claim(self, dst: Any, database: str, key: str, orgs: Any, *, after: Any = None) -> int:
        self.claims[key] = sorted(set(orgs))
        return 0

    def recorded(self, client: Any, database: str, key: str) -> dict[Any, cc.Done]:
        if key not in self.orgs:
            return {}
        return {cc.ORGS_RECORD: cc.Done(json.dumps(self.orgs[key]), 0, 0)}


class _Here:
    """This deployment's stores as an abandon reads and deletes them: each step it takes,
    in order, and the rows of each org it holds, by database."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, records: _Records, **kw: Any) -> None:
        from server.cli import absorb_objects
        from server.core import object_store

        self.records, self.steps = records, list[str]()
        self.rows = {"loom": {"acme": 5, "sandbox": 2}, "sli": {"acme": 1}}
        self.landed: set[str] = kw.get("landed", set())
        self.committed: bool = kw.get("committed", False)
        here = move_ch.Endpoint("here", "loom", lambda: None, "server")
        monkeypatch.setattr(ia, "_refuse_lite_or_cell", lambda *, postgres: kw.get("pg", False))
        monkeypatch.setattr(ia, "_here", lambda settings: None)
        monkeypatch.setattr(move_ch, "server_endpoint", lambda address: here)
        monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
        monkeypatch.setattr(move_ch, "telemetry_database", lambda client, database: "sli")
        monkeypatch.setattr(ia, "_landed", lambda dst, database, key: key in self.landed)
        monkeypatch.setattr(absorb_objects, "here", lambda: absorb_objects.Relocation("s3://b/r"))
        monkeypatch.setattr(
            cc, "copied_objects", lambda dst, db, orgs, root: [f"{root}/{o}" for o in orgs]
        )
        monkeypatch.setattr(cc, "held_rows", self.held_rows)
        monkeypatch.setattr(cc, "drop_orgs", self.drop_orgs)
        monkeypatch.setattr(cc, "mark_abandon", lambda dst, db, key: self.steps.append("mark"))
        monkeypatch.setattr(cc, "forget_units", lambda dst, db, key: self.steps.append("units"))
        monkeypatch.setattr(cc, "forget_absorb", self.forget)
        monkeypatch.setattr(ia, "_forget_move", lambda c, db, key: self.steps.append("move row"))
        monkeypatch.setattr(ia._PgSide, "copied", lambda side, key: self.committed)
        monkeypatch.setattr(ia._PgSide, "drop_worker_state", lambda side, o: self.drop_state(o))

        async def delete(locations: list[str]) -> None:
            self.steps.append(f"objects {', '.join(locations)}")

        monkeypatch.setattr(object_store, "delete_locations", delete)

    def held_rows(
        self, client: Any, db: str, orgs: Any, *, but_started: bool = False
    ) -> dict[str, dict[str, int]]:
        held = {o: n for o, n in self.rows[db].items() if o in orgs}
        return {"memory": held} if held else {}

    def drop_orgs(self, dst: Any, db: str, orgs: Any) -> dict[str, int]:
        self.steps.append(f"rows {db} {', '.join(orgs)}")
        return {"memory": sum(n for o, n in self.rows[db].items() if o in orgs)}

    def drop_state(self, orgs: list[str]) -> int:
        self.steps.append(f"vector state {', '.join(orgs)}")
        return 4

    def forget(self, dst: Any, db: str, key: str) -> None:
        self.steps.append("record, then claim")
        self.records.orgs.pop(key, None)
        self.records.claims.pop(key)


@pytest.mark.parametrize("postgres", [False, True])
def test_an_abandon_deletes_what_the_absorb_copied_here_then_its_record_and_its_claim(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """acme's check passed, and its passes copied rows of it: the abandon marks the absorb
    abandoned, deletes its units, then those objects, rows and the vector state derived
    from them, then the move row, the record and mark and, last, the claim. sandbox is
    claimed alone, its check refused: its rows here are another's and stay. A dry run
    deletes nothing, and once abandoned the absorb is gone."""
    own = "absorb:d:*"
    records = _Records(monkeypatch)
    records.begin(own, ["acme"])
    records.claims[own] = ["acme", "sandbox"]
    here = _Here(monkeypatch, records, pg=postgres)
    lines: list[str] = []
    assert ia.abandon(own, say=lines.append) == ia.Outcome(["acme", "sandbox"])
    state = ", and the vector state this deployment's workers derived" if postgres else ""
    assert lines == [
        "Abandon the absorb of acme, sandbox from deployment d (http://team-b:8123/loom)",
        f"  deletes what its passes copied here of acme: 6 rows, 1 objects in this "
        f"deployment's bucket{state}",
        "  then its record and its claim: the orgs' names are free here again",
    ]
    assert here.steps == [] and own in records.claims
    lines.clear()
    assert ia.abandon(own, dry_run=False, say=lines.append) == ia.Outcome(["acme", "sandbox"])
    assert here.steps == [
        "mark",
        "units",
        "objects s3://b/r/acme",
        "rows loom acme",
        "rows sli acme",
        *(["vector state acme"] if postgres else []),
        "move row",
        "record, then claim",
    ]
    assert lines[-1] == (
        f"✓ abandoned: deleted 6 rows, 1 objects in this deployment's bucket and "
        f"{4 if postgres else 0} vector state rows it copied or derived here; acme, sandbox "
        "are free here again"
    )
    assert records.claims == records.orgs == {}
    with pytest.raises(ia.AbsorbRefused, match=r"no absorb absorb:d:\* is begun here"):
        ia.abandon(own, dry_run=False, say=lines.append)


def test_an_abandon_of_a_claim_a_stopped_first_pass_left_deletes_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first pass stopped while it checked sandbox, and could not delete its claim: no
    record names sandbox, so nothing here is the absorb's, and the abandon lets the claim
    go alone."""
    records = _Records(monkeypatch)
    records.claims["absorb:d:sandbox"] = ["sandbox"]
    here = _Here(monkeypatch, records)
    lines: list[str] = []
    ia.abandon("absorb:d:sandbox", say=lines.append)
    assert lines[1] == (
        "  deletes what its passes copied here of none of them: 0 rows, 0 objects in this "
        "deployment's bucket"
    )
    ia.abandon("absorb:d:sandbox", dry_run=False, say=lines.append)
    assert here.steps == ["mark", "units", "objects ", "move row", "record, then claim"]
    assert records.claims == {}


def test_an_abandon_is_refused_once_the_absorb_landed_or_its_postgres_copy_committed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = _Records(monkeypatch)
    records.begin("absorb:d:acme", ["acme"])
    here = _Here(monkeypatch, records, pg=True, committed=True, landed={"absorb:d:globex"})
    with pytest.raises(ia.AbsorbRefused, match="the absorb absorb:d:globex landed here"):
        ia.abandon("absorb:d:globex", dry_run=False)
    with pytest.raises(ia.AbsorbRefused, match="finish it with the last pass"):
        ia.abandon("absorb:d:acme", dry_run=False)
    assert here.steps == [] and records.claims == {"absorb:d:acme": ["acme"]}


@pytest.mark.parametrize(
    ("argv", "refused"),
    [
        (["--abandon", "absorb:d:*", "--org", "acme"], "drop --org"),
        (
            ["--abandon", "absorb:d:*", "--from-clickhouse", URL, "--live"],
            "drop --from-clickhouse, --live",
        ),
        ([], "name the source with --from-clickhouse, or an absorb with --abandon"),
    ],
)
def test_loom_instance_absorb_abandon_takes_the_absorb_alone(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], refused: str
) -> None:
    import argparse

    p = argparse.ArgumentParser()
    ia.add_absorb_parser(p.add_subparsers())
    monkeypatch.setattr(ia, "abandon", lambda *a, **k: pytest.fail("abandoned"))
    monkeypatch.setattr(ia, "absorb", lambda *a, **k: pytest.fail("absorbed"))
    with pytest.raises(SystemExit, match=re.escape(refused)):
        ia._cli(p.parse_args(["absorb", *argv]))
    ran: list[tuple[str, bool, bool]] = []
    held: list[bool] = []

    def alone(work: Any, *, why: str) -> Any:
        held.append(True)
        try:
            return work(lambda: False)
        finally:
            held.pop()

    monkeypatch.setattr(ia, "_run_alone", alone)
    monkeypatch.setattr(
        ia, "abandon", lambda key, *, dry_run: ran.append((key, dry_run, bool(held)))
    )
    # The dry run deletes nothing and takes no lease; the run that deletes holds it.
    for flags, dry_run in (([], True), (["--apply"], False)):
        assert ia._cli(p.parse_args(["absorb", "--abandon", "absorb:d:*", *flags])) == 0
        assert ran.pop() == ("absorb:d:*", dry_run, not dry_run)


def test_a_cli_run_on_lite_is_refused_before_the_lease_and_only_a_run_that_applies_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Loom Lite an abandon or a `--live` pass that applies is refused with what to run
    instead before any lease is asked for. Elsewhere a pass that applies runs under the
    lease, and a dry run does not."""
    import argparse

    from server.core.lite_command import lite_flags
    from server.identity.domain import deployment_versions as rules

    p = argparse.ArgumentParser()
    ia.add_absorb_parser(p.add_subparsers())
    monkeypatch.setattr(ia, "_run_alone", lambda work, *, why: pytest.fail("the lease"))
    monkeypatch.setattr(settings, "storage", "chdb")
    lite = rules.absorb_on_lite(lite_flags(settings.chdb_path), postgres=False)
    for argv in (
        ["--abandon", "absorb:d:*", "--apply"],
        ["--from-clickhouse", URL, "--live", "--apply"],
    ):
        with pytest.raises(SystemExit, match=re.escape(lite)):
            ia._cli(p.parse_args(["absorb", *argv]))
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(ia, "_refuse_this_deployment", lambda request: False)
    monkeypatch.setattr(ia, "_refuse_before_rollout", lambda: None)
    held: list[bool] = []

    def alone(work: Any, *, why: str) -> Any:
        held.append(True)
        try:
            return work(lambda: False)
        finally:
            held.pop()

    ran: list[tuple[bool, bool]] = []

    def absorb(request: Any, stop: Any = None) -> Any:
        ran.append((request.dry_run, bool(held)))
        return ia.Outcome([], landed=False)

    monkeypatch.setattr(ia, "_run_alone", alone)
    monkeypatch.setattr(ia, "absorb", absorb)
    for flag, dry_run in (("--dry-run", True), ("--apply", False)):
        assert ia._cli(p.parse_args(["absorb", "--from-clickhouse", URL, flag])) == 0
        assert ran.pop() == (dry_run, not dry_run)


@pytest.mark.parametrize("fails", [None, "busy", "unavailable", "lost", "work"])
def test_a_cli_run_that_applies_holds_the_absorb_lease_while_it_works(
    monkeypatch: pytest.MonkeyPatch, fails: str | None
) -> None:
    """`loom instance absorb` runs a pass or an abandon that applies in a thread, holding
    `ABSORB_LEASE` on this deployment's stores until the thread ends; the thread finds the
    loop and the client that hold it. A lease another run
    holds, a lease store that does not answer and a lease lost each end the command with
    what to do, not a traceback. A pass that fails, which may have deleted an org's
    directory row, still gives the configured orgs theirs back before its refusal."""
    from server.cli import _ch
    from server.core import leases

    held: list[bool] = []

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float, ch: Any) -> Any:
        assert (name, ttl_s, ch) == (ia.ABSORB_LEASE, ia._LEASE_S, "stores")
        if fails == "busy":
            raise leases.LeaseBusy(name)
        if fails == "unavailable":
            raise leases.LeaseUnavailable("the lease store did not answer")
        held.append(True)
        try:
            yield
        finally:
            held.pop()
        if fails == "lost":
            raise leases.LeaseLost(name)

    def connected(go: Any, *, org_free: Any) -> Any:
        return asyncio.run(go("stores"))

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(_ch, "run_control_connected", connected)
    seen: list[tuple[bool, bool, bool, Any]] = []
    given_back: list[tuple[bool, int]] = []

    async def give_rows_back(say: Any) -> None:
        assert say is print
        given_back.append((bool(held), len(seen)))

    monkeypatch.setattr(ia, "give_rows_back", give_rows_back)

    def work(stop: Any) -> str:
        runner = ia._RUNNER.get()
        main = threading.current_thread() is threading.main_thread()
        seen.append((bool(held), main, stop(), runner and (runner[0].is_running(), runner[1])))
        if fails == "work":
            raise ia.AbsorbRefused("the source went away; run it again to resume")
        return "done"

    refusals = {
        "busy": "another absorb pass or abandon runs in this deployment: run this once it ends",
        "unavailable": "the lease that runs one absorb pass or abandon at a time cannot be "
        "taken: the lease store did not answer",
        "lost": "the run lost the lease that runs one absorb pass or abandon at a time: run "
        "it again, which goes on from where it ended",
        "work": "the source went away; run it again to resume",
    }
    if fails is None:
        assert ia._run_alone(work, why="copies") == "done"
    else:
        with pytest.raises(ia.AbsorbRefused, match=f"^{re.escape(refusals[fails])}$"):
            ia._run_alone(work, why="copies")
    ran = [(True, False, False, (True, "stores"))]
    assert seen == ([] if fails in ("busy", "unavailable") else ran)
    # Once the work ended, still under the lease: the configured orgs' rows come back.
    assert given_back == ([] if fails in ("busy", "unavailable") else [(True, 1)])
    assert held == []


def test_a_pass_whose_step_is_cancelled_holds_the_lease_until_its_thread_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loop's shutdown cancels every task, the pass's thread step included. The step
    outlasts that cancel until its thread, told to stop, ends, so the lease is let go
    only then. Fails when the step is a task over `asyncio.to_thread`, which the cancel
    ends while its thread still copies."""
    from server.cli import _ch
    from server.core import leases

    held: list[bool] = []
    started = threading.Event()
    ended_holding: list[bool] = []

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float, ch: Any) -> Any:
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    async def shut_down(go: Any) -> None:
        task = asyncio.ensure_future(go("stores"))
        await asyncio.to_thread(started.wait)
        for other in asyncio.all_tasks():
            if other is not asyncio.current_task():
                other.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def work(stop: Any) -> str:
        started.set()
        while not stop():
            time.sleep(0.01)
        time.sleep(0.05)  # it takes a moment to stop
        ended_holding.append(bool(held))
        return "done"

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(
        _ch, "run_control_connected", lambda go, *, org_free: asyncio.run(shut_down(go))
    )
    monkeypatch.setattr(ia, "give_rows_back", lambda say: pytest.fail("rows given back"))
    ia._run_alone(work, why="copies")
    assert ended_holding == [True]
    assert held == []


class _HeldSide:
    """This deployment's Postgres, holding rows of `held`."""

    def __init__(self, held: set[str]) -> None:
        self.held = held

    def refuse_held(self, orgs: list[str]) -> None:
        if rows := {"memory_store": 3} if self.held & set(orgs) else {}:
            ia._refuse_held_here(rows)


_WINDOW = {
    "an absorb from another deployment": "names sandbox from deployment d2",
    "another absorb of the source": "an absorb of sandbox from x was begun here",
    "rows this deployment's ClickHouse holds": "this deployment already holds sandbox",
    "rows this deployment's Postgres holds": "Postgres already holds rows of these orgs",
}


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> Iterator[Runner]:
    """A pass the test drives finds the run holding the absorb's lease, the take and release
    of each org's lease in `runner.steps`."""
    with absorb_runner(monkeypatch, []) as held:
        yield held


@pytest.mark.usefixtures("runner")
@pytest.mark.parametrize("since", _WINDOW)
@pytest.mark.parametrize("resuming", [False, True])
def test_a_pass_checks_its_new_orgs_again_once_claimed_and_puts_its_claim_back(
    monkeypatch: pytest.MonkeyPatch, since: str, resuming: bool
) -> None:
    """sandbox passed the checks of a pass of every org the source holds, then something
    took it here before the pass claimed it. Once the claim names sandbox the pass checks
    it again, puts its claim back as it was and refuses, before a unit copies a row: on a
    first pass it deletes its claim, so the next run of `*`, or of some orgs, is a first
    pass and no absorb of the whole source reads as begun."""
    own = "absorb:d:*"
    records = _Records(monkeypatch)
    if since == "an absorb from another deployment":
        records.begin("absorb:d2:sandbox", ["sandbox"])
    if since == "another absorb of the source":
        records.begin("absorb:d:sandbox", ["sandbox"])
    held = {"sandbox"} if since == "rows this deployment's ClickHouse holds" else set()
    monkeypatch.setattr(cc, "held_orgs", lambda c, db, orgs: {o: 1 for o in orgs if o in held})
    monkeypatch.setattr(cc, "held_rows", lambda c, db, orgs, **_: {})
    side = _HeldSide({"sandbox"}) if "Postgres" in since else None
    checked = _checked(side, held=("acme", "sandbox"))
    landing = ia._Landing(checked, ["acme", "sandbox"], own, None, None)  # type: ignore[arg-type]
    if resuming:
        records.begin(own, ["acme"])
    before = dict(records.orgs), dict(records.claims)
    with pytest.raises(ia.AbsorbRefused, match=_WINDOW[since]) as refused:
        landing._track_orgs(records.recorded(None, "loom", own), False, lambda line: None)
    assert (records.orgs, records.claims, records.dropped) == (*before, [])
    if since == "an absorb from another deployment":
        # A resumed pass's new orgs joined the source since its first: they leave it.
        assert ("took these on since" in str(refused.value)) is resuming
    if not resuming:
        assert records.recorded(None, "loom", own) == {}
        ia._refuse_beside_whole(checked)
    # Once nothing took sandbox here, the pass claims and records it, its own claim not
    # refusing it.
    records.orgs = {k: v for k, v in records.orgs.items() if k == own}
    records.claims = {k: v for k, v in records.claims.items() if k == own}
    held.clear()
    landing.checked = _checked(None, held=("acme", "sandbox"))
    landing._track_orgs(records.recorded(None, "loom", own), False, lambda line: None)
    assert records.orgs == records.claims == {own: ["acme", "sandbox"]}
    # Checked once claimed, before the record names them: a start's rows of them go.
    assert records.dropped == [["sandbox"] if resuming else ["acme", "sandbox"]]


def _second_read(
    monkeypatch: pytest.MonkeyPatch, records: _Records, steps: list[str], found: dict[str, Any]
) -> None:
    """The pass's checks find no row of its orgs here; its read again of their directory and
    admin rows finds `found` (table -> org -> rows). That read and the deletion of a start's
    rows are logged in `steps`."""

    def held_rows(c: Any, db: str, orgs: Any, *, tables: Any = None, **_: Any) -> Any:
        if tables is None:
            return {}
        steps.append(f"read {', '.join(tables)} of {', '.join(orgs)}")
        return found

    drop = records.drop_started

    def drop_started(dst: Any, database: str, orgs: list[str]) -> list[str]:
        steps.append(f"delete the start's rows of {', '.join(orgs)}")
        return drop(dst, database, orgs)

    monkeypatch.setattr(cc, "held_orgs", lambda c, db, orgs: {})
    monkeypatch.setattr(cc, "held_rows", held_rows)
    monkeypatch.setattr(cc, "drop_started", drop_started)


@pytest.mark.parametrize("postgres", [False, True])
def test_a_pass_deletes_a_starts_rows_of_its_new_orgs_under_clickhouse_alone(
    monkeypatch: pytest.MonkeyPatch, runner: Runner, postgres: bool
) -> None:
    """A start writes an org a directory row under the ClickHouse authority alone
    (`local_orgs.configure`): a pass under the Postgres authority deletes none, and reads
    nothing and takes no lease for it. Under the ClickHouse authority the pass holds each
    new org's lease, which every write of an org's directory and admin rows takes, while it
    reads those rows again and deletes the start's, so none written meanwhile is missed.
    The pass names the orgs whose row it deleted."""
    own = "absorb:d:*"
    records = _Records(monkeypatch)
    records.start_rows = {"acme"}
    _second_read(monkeypatch, records, runner.steps, {})
    side = _HeldSide(set()) if postgres else None
    checked = _checked(side, held=("acme", "globex"))
    landing = ia._Landing(checked, ["acme", "globex"], own, None, None)  # type: ignore[arg-type]
    lines: list[str] = []
    landing._track_orgs({}, False, lines.append)
    assert records.orgs == {own: ["acme", "globex"]}
    assert records.dropped == ([] if postgres else [["acme", "globex"]])
    said = (
        "  deleted the directory row a start gave org 'acme' here: org.update and "
        "org.admin.add refuse them until the absorb lands them or lets them go"
    )
    assert lines == ([] if postgres else [said])
    assert runner.steps == (
        []
        if postgres
        else [
            "take org-directory:acme",
            "take org-directory:globex",
            "read org_admins, org_directory of acme, globex",
            "delete the start's rows of acme, globex",
            "release org-directory:acme",
            "release org-directory:globex",
        ]
    )


_WRITTEN_MEANWHILE = {
    "an org.update's row": {"org_directory": {"sandbox": 1}},
    "an admin row": {"org_admins": {"sandbox": 1}},
    "a change holding the lease": {},
}


@pytest.mark.parametrize("meanwhile", _WRITTEN_MEANWHILE)
@pytest.mark.parametrize("resuming", [False, True])
def test_a_row_written_between_the_check_and_the_orgs_lease_refuses_the_pass(
    monkeypatch: pytest.MonkeyPatch, runner: Runner, meanwhile: str, resuming: bool
) -> None:
    """An org.update or the host's `loom org admin add` read sandbox's row before the pass
    claimed it and wrote after its check. Its write holds sandbox's lease, so it landed
    before the pass reads the org's directory and admin rows again under that lease, which
    refuses sandbox, or it still holds the lease, which the pass waits for and then refuses.
    The pass deletes no row, and puts its claim back as it was. Fails when the pass deletes
    a start's row with no lease and no second read: the row would land beside the claim,
    and the absorb's next pass would delete it as its own copy."""
    own = "absorb:d:*"
    records = _Records(monkeypatch)
    if resuming:
        records.begin(own, ["acme"])
    _second_read(monkeypatch, records, runner.steps, _WRITTEN_MEANWHILE[meanwhile])
    if meanwhile == "a change holding the lease":
        runner.busy.add("org-directory:sandbox")
    checked = _checked(None, held=("acme", "sandbox"))
    landing = ia._Landing(checked, ["acme", "sandbox"], own, None, None)  # type: ignore[arg-type]
    before = dict(records.orgs), dict(records.claims)
    with pytest.raises(ia.AbsorbRefused) as refused:
        landing._track_orgs(records.recorded(None, "loom", own), False, lambda line: None)
    assert (records.orgs, records.claims, records.dropped) == (*before, [])
    new = "sandbox" if resuming else "acme, sandbox"
    if meanwhile == "a change holding the lease":
        which = "org 'sandbox'" if resuming else "orgs 'acme', 'sandbox'"
        assert str(refused.value) == f"another change of {which} is running: run the pass again"
        assert not any(step.startswith("read") for step in runner.steps)
    else:
        table = next(iter(_WRITTEN_MEANWHILE[meanwhile]))
        assert str(refused.value).startswith(
            f"this deployment's ClickHouse holds rows of org 'sandbox' ({table} 1), though no "
            "account, namespace or memory"
        )
        leased = new.split(", ")
        assert runner.steps == [
            *(f"take org-directory:{o}" for o in leased),
            f"read org_admins, org_directory of {new}",
            *(f"release org-directory:{o}" for o in leased),
        ]


_LEASE_FAILURES = {
    "a lease store that does not answer": (
        "the leases of orgs 'acme', 'sandbox' were not taken (the lease store did not answer"
    ),
    "a step past its share of the leases": (
        "reading and deleting the start's rows of orgs 'acme', 'sandbox' ran past its share "
        "of their leases, and may have deleted them: run the pass again"
    ),
}


@pytest.mark.parametrize("failure", _LEASE_FAILURES)
def test_a_pass_whose_step_under_the_orgs_leases_fails_puts_its_claim_back(
    monkeypatch: pytest.MonkeyPatch, runner: Runner, failure: str
) -> None:
    """The pass refuses, saying what happened, and puts its claim back as it was, so no
    record names the orgs and the next pass checks them again. A step past its share of the
    leases was waited for, and deleted the start's rows: the run that ends the pass gives a
    configured org its row back (`give_rows_back`)."""
    from server.core import org_admins

    own = "absorb:d:*"
    records = _Records(monkeypatch)
    _second_read(monkeypatch, records, runner.steps, {})
    late = failure == "a step past its share of the leases"
    if late:
        monkeypatch.setattr(org_admins, "LEASE_TTL_S", 1.0)  # 0.4 s for the step
        drop = cc.drop_started

        def slow_drop(dst: Any, database: str, orgs: list[str]) -> list[str]:
            time.sleep(0.8)
            return drop(dst, database, orgs)

        monkeypatch.setattr(cc, "drop_started", slow_drop)
    else:
        runner.unavailable.add("org-directory:sandbox")
    checked = _checked(None, held=("acme", "sandbox"))
    landing = ia._Landing(checked, ["acme", "sandbox"], own, None, None)  # type: ignore[arg-type]
    with pytest.raises(ia.AbsorbRefused) as refused:
        landing._track_orgs({}, False, lambda line: None)
    assert str(refused.value).startswith(_LEASE_FAILURES[failure])
    assert records.claims == records.orgs == {}
    assert records.dropped == ([["acme", "sandbox"]] if late else [])
    if late:
        assert runner.steps == [
            "take org-directory:acme",
            "take org-directory:sandbox",
            "read org_admins, org_directory of acme, sandbox",
            "delete the start's rows of acme, sandbox",
            "release org-directory:acme",
            "release org-directory:sandbox",
        ]
    else:  # acme's lease, taken before sandbox's failed, is given back
        assert runner.steps == ["take org-directory:acme", "release org-directory:acme"]


def test_the_leased_steps_refusal_lists_its_orgs_together_or_counts_them() -> None:
    """A refusal lists names together or not at all (`quoted_names`): orgs past the bound
    on a listed name are counted, never cut to the leading ones."""
    assert ia._orgs_named(["acme"]) == "org 'acme'"
    assert ia._orgs_named(["acme", "it's"]) == "orgs 'acme', 'it\\x27s'"
    assert ia._orgs_named([f"org-{i:03d}-{'x' * 40}" for i in range(100)]) == "100 orgs"


def test_a_pass_outside_the_absorbs_lease_fails_before_it_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step under the orgs' leases runs on the loop of the run holding the absorb's
    lease (`alone`), which every runner holds: a pass with none recorded claims nothing."""
    records = _Records(monkeypatch)
    checked = _checked(None, held=("acme",))
    landing = ia._Landing(checked, ["acme"], "absorb:d:acme", None, None)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="runs outside the absorb's lease"):
        landing._track_orgs({}, False, lambda line: None)
    assert records.claims == records.orgs == {}


@pytest.mark.usefixtures("runner")
@pytest.mark.parametrize("resuming", [False, True])
def test_a_check_that_fails_after_the_claim_puts_the_claim_back(
    monkeypatch: pytest.MonkeyPatch, resuming: bool
) -> None:
    """A ClickHouse error while the pass checks its new orgs again leaves the claim and the
    record as they were: no record names an org whose check did not pass, and a first pass
    leaves no claim refusing others the orgs."""
    own = "absorb:d:*"
    records = _Records(monkeypatch)

    def timed_out(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Code: 159. TIMEOUT_EXCEEDED")

    monkeypatch.setattr(cc, "held_orgs", lambda c, db, orgs: {})
    monkeypatch.setattr(cc, "held_rows", timed_out)
    checked = _checked(None, held=("acme", "sandbox"))
    landing = ia._Landing(checked, ["acme", "sandbox"], own, None, None)  # type: ignore[arg-type]
    if resuming:
        records.begin(own, ["acme"])
    before = dict(records.orgs), dict(records.claims)
    with pytest.raises(RuntimeError, match="TIMEOUT_EXCEEDED"):
        landing._track_orgs(records.recorded(None, "loom", own), False, lambda line: None)
    assert (records.orgs, records.claims) == before


@pytest.mark.usefixtures("runner")
@pytest.mark.parametrize("resuming", [False, True])
def test_a_claim_left_naming_unchecked_orgs_lets_no_pass_take_them_unchecked(
    monkeypatch: pytest.MonkeyPatch, resuming: bool
) -> None:
    """The check after the claim fails, and so does the write that puts the claim back:
    the claim still names sandbox, which keeps it from others, and the record does not. The
    next pass checks sandbox again, its own claim not refusing it, and one of a source that
    let sandbox go since deletes nothing of it here, as no record says it was copied."""
    own = "absorb:d:*"
    records = _Records(monkeypatch)
    if resuming:
        records.begin(own, ["acme"])
    held = {"sandbox"}
    monkeypatch.setattr(cc, "held_orgs", lambda c, db, orgs: {o: 1 for o in orgs if o in held})
    monkeypatch.setattr(cc, "held_rows", lambda c, db, orgs, **_: {})
    landing = ia._Landing(  # type: ignore[arg-type]
        _checked(None, held=("acme", "sandbox")), ["acme", "sandbox"], own, None, None
    )

    def lost(*args: Any, **kwargs: Any) -> None:
        raise OSError("connection reset")

    claim = records.claim
    monkeypatch.setattr(cc, "claim_orgs", lambda *a, **k: claim(*a, **k) if not k else lost())
    monkeypatch.setattr(cc, "forget_claim", lost)
    with pytest.raises(OSError, match="connection reset"):
        landing._track_orgs(records.recorded(None, "loom", own), False, lambda line: None)
    assert records.claims[own] == ["acme", "sandbox"]
    assert records.orgs == ({own: ["acme"]} if resuming else {})
    done = records.recorded(None, "loom", own)
    asked = _resumed_preflight(monkeypatch, held, records.claims)
    request = ia.Request(clickhouse="http://source:8123", live=True)
    with pytest.raises(ia.AbsorbRefused, match="this deployment already holds sandbox"):
        ia._preflight(request, _checked(), ["acme", "sandbox"], done, False, print, own=own)
    assert asked == ([["sandbox"]] if resuming else [["acme", "sandbox"]])
    # The source let sandbox go: no record says the absorb copied it, so nothing is deleted.
    gone = ia._Landing(  # type: ignore[arg-type]
        _checked(None, held=("acme",)), ["acme"], own, None, None
    )
    assert gone.orgs_left(done, False) == []


def test_a_pass_whose_record_s_check_refuses_records_no_move_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record of the orgs comes before the pass's move row: a first pass its check
    refuses leaves no absorb here reading as copying."""
    from server.cli import absorb_objects

    moves: list[Any] = []

    def refused(self: Any, done: Any, committed: bool, say: Any) -> None:
        raise ia.AbsorbRefused("names sandbox from deployment d2")

    monkeypatch.setattr(ia._Landing, "_track_orgs", refused)
    monkeypatch.setattr(ia, "_record_move", lambda client, db, row, say: moves.append(row))
    monkeypatch.setattr(absorb_objects, "here", lambda: None)
    checked = _checked()
    landing = ia._Landing(checked, ["acme"], "absorb:d:acme", None, None)  # type: ignore[arg-type]
    request = ia.Request(clickhouse="http://source:8123", live=True, dry_run=False)
    with pytest.raises(ia.AbsorbRefused, match="from deployment d2"):
        landing.run(request, {}, {}, lambda line: None, lambda: False)
    assert moves == []


def test_a_resumed_pass_checks_this_postgres_for_the_orgs_new_to_the_absorb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks: list[tuple[list[str], list[str]]] = []

    class Side:
        def check(self, orgs: list[str], fresh: list[str]) -> tuple[int, dict[str, str]]:
            checks.append((orgs, fresh))
            return 0, {}

        def serving(self) -> list[str]:
            return []

        def plan(self, orgs: list[str], live: bool, copied: bool) -> dict[str, int]:
            return {}

    _resumed_preflight(monkeypatch, set(), {})
    request = ia.Request(clickhouse="http://source:8123", live=True)
    done = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)}
    ia._preflight(
        request, _checked(Side()), ["acme", "sandbox"], done, False, lambda line: None, own=""
    )
    ia._preflight(request, _checked(Side()), ["acme"], {}, False, lambda line: None, own="")
    assert checks == [(["acme", "sandbox"], ["sandbox"]), (["acme"], ["acme"])]


class _GoesOn(Exception):
    """The pass got past its refusals to its checks of the orgs."""


class _PostgresSide:
    """A Postgres side whose copy committed `copied` orgs, or none."""

    def __init__(self, copied: list[str] | None = None) -> None:
        self.orgs = copied

    def copied(self, absorb_id: str) -> bool:
        return self.orgs is not None

    def copied_orgs(self, absorb_id: str) -> list[str] | None:
        return self.orgs


# The refusal of the org a call naming none acts in (`ia._refuse_default_org`), 'acme'.
_DEFAULT_ORG_REFUSAL = (
    "every call that names no org acts in org 'acme' here (self_signup_org: with auth off "
    "each call without a token, with auth on a `*` token's), and an absorb lands orgs that "
    "are new here: set self_signup_org on every process here to a name no org uses and keep "
    "it until the absorb lands"
)


def _absorb_of_the_default_org(
    monkeypatch: pytest.MonkeyPatch, side: Any, auth_on: bool
) -> tuple[Callable[..., None], dict[str, list[str]], dict[str, dict[str, Any]]]:
    """An `absorb` of a source holding acme and sandbox where self_signup_org is acme, whose
    pass raises `_GoesOn` past its refusals; with the claims and records it reads."""

    def checks(*args: Any, **kwargs: Any) -> Any:
        raise _GoesOn

    begun: dict[str, list[str]] = {}
    records: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(settings, "self_signup_org", "acme")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: auth_on)
    checked = _checked(side, held=("acme", "sandbox"))
    monkeypatch.setattr(ia, "_checked", lambda request, say: checked)
    monkeypatch.setattr(ia, "_absorb_key", lambda checked, orgs: "absorb:d:" + ",".join(orgs))
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: records.get(key, {}))
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: begun)
    monkeypatch.setattr(ia, "_move_row", lambda client, db, key, role: None)
    monkeypatch.setattr(ia, "_refuse_beside_whole", lambda checked: None)
    monkeypatch.setattr(ia, "_refuse_beside_named", lambda checked, orgs, **kw: None)
    monkeypatch.setattr(ia, "_wait_for_erasures", checks)
    monkeypatch.setattr(ia, "_preflight", checks)

    def absorb(*orgs: str, as_org: str | None = None, dry_run: bool = False) -> None:
        request = ia.Request(
            clickhouse="http://source:8123", orgs=orgs, as_org=as_org, dry_run=dry_run
        )
        ia.absorb(request, say=lambda line: None)

    return absorb, begun, records


@pytest.mark.parametrize("auth_on", [False, True])
@pytest.mark.parametrize("postgres", [False, True])
def test_every_pass_refuses_the_org_a_call_naming_none_acts_in_whatever_auth_says(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, auth_on: bool
) -> None:
    """Fails when a pass takes `self_signup_org`: every call that names no org acts in it
    here, with auth off each call without a token and with auth on a `*` token's, and each
    pass deletes its orgs' rows here as its own copies. A first pass, its dry run and a
    resumed pass refuse it under either authority, before they wait for the source's
    erasures or check the orgs. A first pass on ClickHouse alone offers `--as-org`; a
    resumed one names its absorb's abandon, since another under a new name would be
    refused beside it. The check is on the orgs that land here: a pass that lands the org
    under another name goes on, and one that lands another org under its name refuses. For
    another org the pass goes on."""
    absorb, begun, records = _absorb_of_the_default_org(
        monkeypatch, _PostgresSide() if postgres else None, auth_on
    )
    first = _DEFAULT_ORG_REFUSAL
    if not postgres:
        first += ", or land the org under another name with --as-org"
    for dry_run in (True, False):
        with pytest.raises(ia.AbsorbRefused) as refused:
            absorb("acme", "sandbox", dry_run=dry_run)
        assert str(refused.value) == first
    key = "absorb:d:acme,sandbox"
    records[key] = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "sandbox"]), 1, 0)}
    begun[key] = ["acme", "sandbox"]
    with pytest.raises(ia.AbsorbRefused) as refused:
        absorb("acme", "sandbox")
    assert str(refused.value) == _DEFAULT_ORG_REFUSAL + ia._abandon_line(key)
    with pytest.raises(_GoesOn):
        absorb("sandbox")
    if not postgres:  # --as-org is ClickHouse's alone
        with pytest.raises(_GoesOn):
            absorb("acme", as_org="globex")
        with pytest.raises(ia.AbsorbRefused) as refused:
            absorb("sandbox", as_org="acme")
        assert str(refused.value) == first


@pytest.mark.parametrize("auth_on", [False, True])
def test_a_refused_pass_of_an_absorb_served_here_offers_no_abandon_and_no_rename(
    monkeypatch: pytest.MonkeyPatch, auth_on: bool
) -> None:
    """Fails when the refusal of `self_signup_org` offers a way no pass can take once the
    absorb's Postgres copy committed and its orgs are served here: no abandon lets it go,
    and `--as-org` is ClickHouse's alone. It waits for the setting alone."""
    absorb, begun, records = _absorb_of_the_default_org(
        monkeypatch, _PostgresSide(["acme", "sandbox"]), auth_on
    )
    key = "absorb:d:acme,sandbox"
    records[key] = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "sandbox"]), 1, 0)}
    begun[key] = ["acme", "sandbox"]
    with pytest.raises(ia.AbsorbRefused) as refused:
        absorb("acme", "sandbox")
    assert str(refused.value) == _DEFAULT_ORG_REFUSAL


@pytest.mark.parametrize("auth_on", [False, True])
def test_a_pass_of_a_landed_absorb_is_not_refused_whatever_auth_says(
    monkeypatch: pytest.MonkeyPatch, auth_on: bool
) -> None:
    """Fails when a pass of an absorb that landed `self_signup_org` is refused: it only
    finishes its fence and deletes nothing here."""
    key = "absorb:d:acme"
    monkeypatch.setattr(settings, "self_signup_org", "acme")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: auth_on)
    monkeypatch.setattr(ia, "_checked", lambda request, say: _checked())
    monkeypatch.setattr(
        cc,
        "recorded",
        lambda client, db, k: (
            {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)} if k == key else {}
        ),
    )
    monkeypatch.setattr(
        ia, "_move_row", lambda client, db, k, role: {"state": "moved"} if k == key else None
    )
    # A refusal reads the begun absorbs for its abandon hint.
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: {})
    lines: list[str] = []
    request = ia.Request(clickhouse="http://source:8123", orgs=["acme"], dry_run=True)
    assert ia.absorb(request, say=lines.append).orgs == ["acme"]
    assert lines[-1] == "✓ acme were absorbed here already"


def test_a_pass_refuses_while_a_process_of_the_source_beats_in_its_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the source's processes beat in its Postgres: a pass
    that is not `--live` refuses while one does, though its ClickHouse names none."""

    class Side:
        def revocation_refusal(self, orgs: list[str]) -> str:
            return ""

        def check(self, orgs: list[str], resuming: bool) -> dict[str, int]:
            return {}

        def serving(self) -> list[str]:
            return ["h1 (blue)"]

    checks = ("_target_checks", "_refuse_begun_elsewhere", "_refuse_custom_retention")
    for name in (*checks, "_check_bucket_objects"):
        monkeypatch.setattr(ia, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(ia, "_bucket_objects", lambda *args, **kwargs: {})
    monkeypatch.setattr(ia, "_serving", lambda src, database: [])
    request = ia.Request(clickhouse="http://source:8123", dry_run=True)
    with pytest.raises(ia.AbsorbRefused, match=r"the source still serves \(h1 \(blue\)\)"):
        ia._preflight(request, _checked(Side()), ["acme"], {}, False, lambda line: None, own="")


def _cached_kinds() -> set[str]:
    """Every grant cache kind the server reads: the grants, and each `org_value` asks for."""
    from server.core import grant_cache

    kinds = {grant_cache.GRANTS}
    for path in sorted((REPO_ROOT / "server").rglob("*.py")):
        source = path.read_text()
        if "org_value(" not in source or path.name == "grant_cache.py":
            continue
        module = importlib.import_module(
            ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)
        )
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("org_value"):
                value: Any = module
                for name in ast.unparse(node.args[0]).split("."):
                    value = getattr(value, name)
                kinds.add(value)
    return kinds


async def test_an_absorb_announces_every_cached_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `announce` leaves out a kind the server caches: a process here would
    answer from what it cached before the absorb until the TTL, a copied publication request
    missing for its holder."""
    from server.core import grant_cache, pg

    told: list[tuple[str, str]] = []

    async def _changed(org: str, *, kind: str) -> None:
        told.append((org, kind))

    monkeypatch.setattr(grant_cache, "changed", _changed)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await ia.announce(["acme", "globex"])
    kinds = _cached_kinds()
    assert {grant_cache.PUBLICATION_REQUESTS, grant_cache.GROUPS} < kinds
    assert sorted(told) == sorted((org, kind) for org in ("acme", "globex") for kind in kinds)


def test_rename_binds_the_two_names_and_refuses_a_different_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = _checked()
    claims: dict[str, list[str]] = {}
    monkeypatch.setattr(cc, "begun_absorbs", lambda *args: claims)
    monkeypatch.setattr(cc, "recorded", lambda *args: {})
    monkeypatch.setattr(ia, "_orgs_key", lambda *args: "absorb:d:*")
    key = ia._pass_key(checked, ["acme"], "west")
    claims[key] = ["west"]
    assert ia._pass_key(checked, ["acme"], "west") == key
    for target in ("east", None):
        with pytest.raises(ia.AbsorbRefused, match="--org acme --as-org west"):
            ia._pass_key(checked, ["acme"], target)
    with pytest.raises(ia.AbsorbRefused, match="--org west --as-org <free-name>") as refusal:
        ia._pass_key(_checked(held=("acme", "west")), ["west"], None)
    assert "--org acme" not in str(refusal.value)
    chain = _checked(held=("acme", "west"))
    second = ia._pass_key(chain, ["west"], "north")
    claims[second] = ["north"]
    for first in (key, second):
        claims[first] = claims.pop(first)
        with pytest.raises(ia.AbsorbRefused, match="--org west --as-org north"):
            ia._pass_key(chain, ["west"], None)
        assert ia._pass_key(chain, ["west"], "north") == second


def test_rename_requires_one_clickhouse_org_and_a_distinct_name() -> None:
    for checked, names, target in [
        (_checked(object()), ["acme"], "west"),
        (_checked(), ["acme", "other"], "west"),
        (_checked(), ["acme"], "acme"),
        (_checked(), ["acme"], "a/b"),
        (_checked(), ["a=b"], "west"),
        (_checked(), ["acme"], ""),
    ]:
        with pytest.raises(ia.AbsorbRefused, match="--as-org"):
            ia._pass_key(checked, names, target)


@pytest.mark.parametrize(
    "table",
    [
        "speaker_suppressions",
        "memory_suggestions",
        "memory_suggestion_rejections",
        "learnings_queue",
        "corrections",
        "memory_user_corrections",
    ],
)
def test_rename_refuses_org_salted_records_before_landing(table: str) -> None:
    class Source:
        def query(self, sql: str, parameters: dict[str, Any], settings: dict[str, Any]) -> Any:
            assert settings["select_sequential_consistency"] == 1
            if "erasure_requests" in sql:
                assert ia.LIVE_SESSION_ROWS in sql
            if "learnings_queue" in sql:
                assert {"query_history", "assistant_turn"} <= set(parameters["draft_kinds"])
            assert parameters["org"] == "acme"
            return type("Result", (), {"result_rows": [(1,)] if table in sql else []})

    with pytest.raises(ia.AbsorbRefused, match=table):
        ia._check_rename(Source(), "loom", "acme")


def test_rename_cannot_take_the_only_new_org_during_a_whole_absorb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A live pass took east. Only acme remains when the operator tries a separate rename.
    whole = "absorb:d:*"
    record = {cc.ORGS_RECORD: cc.Done(json.dumps(["east"]), 1, 0)}
    monkeypatch.setattr(ia, "_checked", lambda *args: _checked(held=("acme",)))
    monkeypatch.setattr(cc, "begun_absorbs", lambda *args: {whole: ["east"]})
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: record if key == whole else {})
    monkeypatch.setattr(cc, "abandon_begun", lambda *args: False)
    monkeypatch.setattr(ia, "_refuse_absorbed_elsewhere", lambda *args: None)
    monkeypatch.setattr(ia, "_move_row", lambda *args: None)
    request = ia.Request(clickhouse="http://source:8123", orgs=("acme",), as_org="west")
    with pytest.raises(ia.AbsorbRefused, match="an absorb of every org"):
        ia.absorb(request)


def test_a_renamed_org_does_not_claim_a_second_source_with_its_new_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = _checked(held=("acme", "west"))
    monkeypatch.setattr(cc, "begun_absorbs", lambda *args: {"absorb:d:*=acme=west": ["west"]})
    key = ia._pass_key(checked, ["west"], "other")
    ia._refuse_beside_named(checked, ["west"], own=key, originals_only=True)
    ia._refuse_beside_named(checked, ["other"], own=key)


def test_rename_recovery_compares_source_orgs_and_names_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "absorb:d:*=acme=west"
    checked = _checked(held=("acme", "west"))
    landed = {"move_id": key, "updated_at": datetime(2029, 1, 1)}
    monkeypatch.setattr(ia, "_landed_rows", lambda *args: [landed])
    monkeypatch.setattr(ia, "_move_row", lambda *args: None)
    monkeypatch.setattr(cc, "begun_absorbs", lambda *args: {})
    for source in ("acme", "west"):
        refusal = ia._Taken(
            f"another deployment took {source}", "use its stores", orgs=[source], at=_TAKEN_AT
        )
        advice = str(ia._taken_elsewhere(checked, key, refusal))
        assert ("acme as west here as well" in advice) == (source == "acme")
        assert "org.delete" not in advice


@pytest.mark.parametrize("orgs", [None, ["acme"]])
def test_another_deployments_rename_names_the_org_to_bring(
    monkeypatch: pytest.MonkeyPatch, orgs: list[str] | None
) -> None:
    monkeypatch.setattr(ia, "_landed_rows", lambda *args: [])
    monkeypatch.setattr(cc, "begun_absorbs", lambda *args: {})
    refusal = ia._Taken(
        "another deployment took acme",
        "use its stores",
        orgs=orgs,
        at=_TAKEN_AT,
        rename=("acme", "west"),
    )
    advice = str(ia._taken_elsewhere(_checked(), "absorb:d:acme", refusal))
    assert "acme as west" in advice
    assert "--org west" in advice
    assert "--org acme" not in advice


def test_a_last_fence_does_not_send_the_operator_to_the_wrong_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ia, "_landed_rows", lambda *args: [])
    monkeypatch.setattr(cc, "begun_absorbs", lambda *args: {})
    checked = _checked(held=("acme", "later"))
    refusal = ia._Taken(
        "another deployment took every org",
        "use its stores",
        at=_TAKEN_AT,
        rename=("later", "east"),
    )
    for selected in (["acme"], ["acme", "later"]):
        advice = str(ia._taken_elsewhere(checked, "absorb:d:*", refusal, selected=selected))
        assert "each selected org" in advice
        assert "--org east" not in advice
    advice = str(ia._taken_elsewhere(checked, "absorb:d:later", refusal, selected=["later"]))
    assert "--org east" in advice
