"""A source's decision mining view, the one object `list` and `inspect` serve as `mining`:
the switch and why it holds, the selection with each container's name, the budget and
quiet period with whether they are the deployment's, today's spend and the documents
waiting, read once the fleet runs the mining worker, why a source that cannot mine is not
mined, and whether a source is rolling."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from server.cli.knowledge_source_inspect import mining_lines
from server.knowledge.api.models_sources import KnowledgeSourceMiningNotice
from server.knowledge.app import decision_mining, mining_view
from server.knowledge.domain import mining, rolling
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.decision_mining import Counts
from server.observability import degradations
from server.settings import settings
from tests.unit.test_knowledge_sources import ATTESTED
from tests.unit.test_mining_view_lines import VECTORS
from tests.unit.test_source_uri_prefix import _assigned

ORG, NS = "acme", "eng"
INBOX, PAGES = "6f1c1e9a-3b8e-4c1a-9d6e-0a1b2c3d4e5f", "7a2d2f0b-4c9f-4d2b-8e7f-1b2c3d4e5f60"


def _chat(**changed: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "eng-chat",
        "kind": "slack",
        "source_id": "id-chat",
        "credential_mode": "shared",
    }
    return KnowledgeSource(**(fields | changed))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Every spend and discovery read, each answering what the case put in `answers`."""
    seen: dict[str, list[Any]] = {"spent": [], "starting": []}

    async def spent(org: str, sources: Any, day: Any, **_: Any) -> dict[str, float]:
        seen["spent"].append(list(sources))
        return {"id-chat": 3.1}

    async def backfilling(org: str, ids: Any) -> set[str]:
        seen["starting"].append(list(ids))
        return {"id-chat"}

    monkeypatch.setattr(mining_view.mining_spend, "for_day", spent)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 25.0)
    monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", 21_600)
    return seen


def _views(
    sources: list[tuple[KnowledgeSource, str]],
    counts: dict[str, Counts] | None,
    names: dict[str, dict[str, str]] | None = None,
    mail: frozenset[str] | None = frozenset(),
    waiting: dict[str, KnowledgeSourceMiningNotice] | None = None,
    windows: dict[str, rolling.Rolling | None] | None = None,
) -> dict[str, Any]:
    """The views of `sources`, each under its own window (`rolling.rolling_of`) unless
    `windows` names one, as a worker-fed source's terms set it."""
    return asyncio.run(
        mining_view.views(
            ORG,
            sources,
            names or {},
            counts,
            mail,
            waiting or {},
            windows={s.name: rolling.rolling_of(s) for s, _ in sources} | (windows or {}),
            uncounted=frozenset(),
            op="knowledge.source.list",
        )
    )


def test_a_view_holds_the_switch_its_reason_the_selection_by_name_and_the_counts(
    reads: dict[str, list[Any]],
) -> None:
    raw = json.dumps(
        {
            "default_reason": "origin_listed",
            "select": {"channels": ["C0B2E7Q1R", "C024BE91L"]},
            "exclude": [{"facet": "label", "values": ["wip", "draft"]}],
            "daily_budget_usd": 7.5,
        }
    )
    counts = {"id-chat": Counts(pending=12, queued=3)}
    view = _views([(_chat(), raw)], counts, {"eng-chat": {"C024BE91L": "#design"}})["eng-chat"]
    assert (view.mine_decisions, view.origin, view.default_reason) == (
        True,
        "chat",
        "origin_listed",
    )
    assert [(s.field, [(v.id, v.name) for v in s.values]) for s in view.select] == [
        ("channels", [("C024BE91L", "#design"), ("C0B2E7Q1R", "")])
    ]
    assert [(e.facet, e.values) for e in view.exclude] == [("label", ["draft", "wip"])]
    assert (view.daily_budget_usd, view.daily_budget_default) == (7.5, False)
    assert (view.quiet_period_s, view.quiet_period_default) == (21_600, True)
    # `pending` is the rows waiting beside the queued ones.
    assert (view.spent_today_usd, view.queued, view.pending) == (3.1, 3, 9)
    assert view.discovering is True and view.not_mined == ""
    assert reads["spent"] == [[(NS, "id-chat")]] and reads["starting"] == [["id-chat"]]


@pytest.mark.parametrize("failing", ["spent", "starting"])
def test_a_failed_spend_or_discovery_read_leaves_its_figures_at_zero_and_is_noted(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Fails when a failed spend or discovery read fails the source list, or takes the
    other read's figures with it, or is not noted."""

    async def refused(*_: Any, **__: Any) -> Any:
        raise OSError("connection refused")

    if failing == "spent":
        monkeypatch.setattr(mining_view.mining_spend, "for_day", refused)
    else:
        monkeypatch.setattr(decision_mining, "backfilling", refused)
    with degradations.scoped() as notes:
        view = _views([(_chat(), "")], {"id-chat": Counts(pending=4)})["eng-chat"]
    assert (view.spent_today_usd, view.discovering) == (
        (0.0, True) if failing == "spent" else (3.1, False)
    )
    assert view.pending == 4
    assert any(str(n).startswith("knowledge.source.list: mining_unread") for n in notes)


def test_a_default_the_switch_no_longer_has_reads_as_set_by_an_admin(
    reads: dict[str, list[Any]],
) -> None:
    raw = json.dumps({"default_reason": "origin_listed"})
    view = _views([(_chat(mine_decisions=False), raw)], {})["eng-chat"]
    assert (view.mine_decisions, view.default_reason) == (False, "set_by_admin")
    # Off, it spends nothing and waits for nothing: no spend or discovery state is read.
    assert (view.spent_today_usd, view.discovering) == (0.0, False)
    assert reads == {"spent": [], "starting": []}


def test_before_the_fleet_mark_no_count_spend_or_discovery_is_read(
    reads: dict[str, list[Any]],
) -> None:
    view = _views([(_chat(), "")], None)["eng-chat"]
    assert (view.spent_today_usd, view.pending, view.queued, view.discovering) == (0.0, 0, 0, False)
    assert (view.daily_budget_usd, view.daily_budget_default) == (25.0, True)
    assert reads["spent"] == [] and reads["starting"] == []


def test_a_source_that_cannot_mine_is_served_why_and_nothing_is_read_for_it(
    reads: dict[str, list[Any]],
) -> None:
    mirrored = _chat(credential_mode="connected", access="mirrored")
    view = _views([(mirrored, "")], {})["eng-chat"]
    assert view.not_mined == mining.refusal(mirrored)
    assert view.model_dump(mode="json")["not_mined"] == view.not_mined
    assert reads == {"spent": [], "starting": []}
    # A source that can mine leaves `not_mined` out of its answer.
    assert "not_mined" not in _views([(_chat(), "")], {})["eng-chat"].model_dump(mode="json")


def test_a_rolling_source_is_shown_on_only_once_an_admin_turned_mining_on(
    reads: dict[str, list[Any]],
) -> None:
    """Fails when a rolling source is served as never mined, or as on from its stored
    switch alone, before an admin turned mining on for it."""
    rolling = _chat(name="decks", kind="gdrive", source_id="id-decks", mine_decisions=True)
    stored = _views([(rolling, "")], {})["decks"]
    assert (stored.not_mined, stored.mine_decisions, stored.origin) == ("", False, "document")
    turned_on = dataclasses.replace(rolling, mining_enabled_at="2026-12-01T00:00:00+00:00")
    assert _views([(turned_on, "")], {})["decks"].mine_decisions is True


def test_a_rolling_source_is_served_its_vector_s_view(reads: dict[str, list[Any]]) -> None:
    """Fails when a rolling source's view drops its flag or its default's reason, or reads
    otherwise on the card and in `inspect` than the shared case says; an attested Drive
    source is not rolling and leaves the flag out."""
    decks = _chat(name="decks", kind="gdrive", source_id="id-decks", mine_decisions=False)
    [vector] = [r for r in VECTORS if r["case"] == "off by default for a rolling source"]
    view = _views([(decks, json.dumps({"default_reason": "rolling"}))], {})["decks"]
    assert view.model_dump(mode="json") == vector["view"]
    assert mining_lines(view.model_dump(mode="json")) == vector["lines"]
    attested = dataclasses.replace(decks, kind_options=ATTESTED)
    assert "rolling" not in _views([(attested, "")], {})["decks"].model_dump(mode="json")


def test_a_rolling_switch_no_admin_turned_on_reads_off_for_being_rolling(
    reads: dict[str, list[Any]],
) -> None:
    """Fails when a rolling source whose switch is stored on with no `mining_enabled_at`
    (an older add's default, or its origin's while its terms were attested) reads on,
    which skips the card's and the CLI's question before mining starts, or with another
    reason; or when a source attested after its add keeps the rolling default's reason."""
    decks = _chat(name="decks", kind="gdrive", source_id="id-decks")
    [vector] = [r for r in VECTORS if r["case"] == "off by default for a rolling source"]
    for raw in ("", json.dumps({"default_reason": "origin_listed"})):
        assert _views([(decks, raw)], {})["decks"].model_dump(mode="json") == vector["view"]
    assert reads == {"spent": [], "starting": []}
    turned_on = dataclasses.replace(decks, mining_enabled_at="2026-12-01T09:00:00+00:00")
    view = _views([(turned_on, json.dumps({"default_reason": "rolling"}))], {})["decks"]
    assert (view.mine_decisions, view.default_reason, view.rolling) == (True, "set_by_admin", True)
    attested = dataclasses.replace(decks, mine_decisions=False, kind_options=ATTESTED)
    view = _views([(attested, json.dumps({"default_reason": "rolling"}))], {})["decks"]
    assert (view.mine_decisions, view.default_reason, view.rolling) == (False, "", False)


def test_a_worker_fed_source_under_a_window_mines_only_on_an_admin_s_switch(
    reads: dict[str, list[Any]],
) -> None:
    """Fails when a source a worker feeds, whose terms in force bound its copies, reads on
    by its origin's default or is not shown rolling, or reads off once an admin set its
    switch; or when one under no window loses its default."""
    inbox = _assigned("inbox", INBOX)
    week = {"inbox": rolling.Rolling(7, True, worker_fed=True)}
    default = json.dumps({"mine_decisions": True, "default_reason": "origin_listed"})
    view = _views([(inbox, default)], {}, mail=frozenset({INBOX}), windows=week)["inbox"]
    assert (view.mine_decisions, view.default_reason, view.rolling) == (False, "rolling", True)
    admin = json.dumps({"mine_decisions": True, "default_reason": "set_by_admin"})
    view = _views([(inbox, admin)], {}, mail=frozenset({INBOX}), windows=week)["inbox"]
    assert (view.mine_decisions, view.default_reason, view.rolling) == (True, "set_by_admin", True)
    view = _views([(inbox, default)], {}, mail=frozenset({INBOX}))["inbox"]
    assert (view.mine_decisions, view.default_reason, view.rolling) == (
        True,
        "origin_listed",
        False,
    )


def test_a_mail_source_is_mined_as_email(reads: dict[str, list[Any]]) -> None:
    """Fails when a worker source whose card holds mail fields is shown another origin than
    the one its default followed."""
    shown = _views(
        [(_assigned("inbox", INBOX), ""), (_assigned("pages", PAGES), "")],
        {},
        mail=frozenset({INBOX}),
    )
    assert (shown["inbox"].origin, shown["pages"].origin) == ("email", "document")


def test_an_assigned_source_s_origin_is_left_empty_while_the_cards_are_unread(
    reads: dict[str, list[Any]],
) -> None:
    """Fails when, with the mail sources' cards unread, an assigned mail source is shown as
    a document source, or its default reason names an origin nobody read, or a native
    source loses the origin its kind gives it."""
    raw = json.dumps({"mine_decisions": True, "default_reason": "origin_listed"})
    shown = _views([(_assigned("inbox", INBOX), raw), (_chat(), "")], {}, mail=None)
    assert (shown["inbox"].origin, shown["inbox"].default_reason) == ("", "")
    assert shown["inbox"].mine_decisions is True
    assert shown["eng-chat"].origin == "chat"


def test_a_view_holds_its_channels_waiting_for_the_mining_notice_and_leaves_none_out(
    reads: dict[str, list[Any]],
) -> None:
    held = KnowledgeSourceMiningNotice(count=1, channels=["C024BE91L"], notice_sha256="a" * 64)
    view = _views([(_chat(), "")], {}, waiting={"eng-chat": held})["eng-chat"]
    assert view.pending_notice == held
    assert view.model_dump(mode="json")["pending_notice"]["channels"] == ["C024BE91L"]
    assert "pending_notice" not in _views([(_chat(), "")], {})["eng-chat"].model_dump(mode="json")
