"""Which sources mine decisions and when a document is mined (`server.knowledge.domain.
mining`), with the mining options a source's controls row stores
(`source_controls.mining_switch`, `mining_json_of`, `MiningOptions.quiet_s`)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.domain import mining
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.recording_copies import SUMMARY_FORMAT
from server.knowledge.domain.source_controls import MiningOptions, mining_switch
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_knowledge_sources import ATTESTED, FOLDER
from tests.unit.test_source_uri_prefix import _assigned

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ON = '{"mine_decisions": true}'


def _native(**kw: object) -> KnowledgeSource:
    """A Drive source holding a terms attestation: not rolling."""
    config = {"folder_ids": [FOLDER]}
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="decks",
        kind="gdrive",
        source_id="id-decks",
        config=config,
        items=domain.items_from_config("gdrive", config),
        kind_options=kw.pop("kind_options", ATTESTED),
        **kw,  # type: ignore[arg-type]
    )


def test_a_native_source_mines_by_its_row_switch() -> None:
    assert mining.eligible(_native()) and mining.mines(_native(), "")
    assert mining.served_mines(_native())
    assert not mining.mines(_native(mine_decisions=False), "")
    # Its controls' mining options are not read.
    assert not mining.mines(_native(mine_decisions=False), ON)
    assert not mining.served_mines(_native(mine_decisions=False))
    assert not mining.mines(_native(active=False), "")


def test_a_rolling_source_mines_only_once_an_admin_turned_mining_on() -> None:
    """Fails when a rolling source is refused, or mines by its stored switch alone."""
    rolling = _native(kind_options={})
    assert mining.refusal(rolling) == "" and mining.eligible(rolling)
    assert not mining.mines(rolling, "") and not mining.served_mines(rolling)
    turned_on = dataclasses.replace(rolling, mining_enabled_at=T0.isoformat())
    assert mining.mines(turned_on, "") and mining.served_mines(turned_on)
    assert not mining.mines(dataclasses.replace(turned_on, mine_decisions=False), "")


def test_an_assigned_source_mines_by_its_controls_switch_alone() -> None:
    """Fails when an assigned source mines with no mining option, or reads its switch from
    its registration row, whose options every assignment rewrites."""
    src = _assigned()
    assert domain.is_assigned(src) and src.mine_decisions
    assert mining.eligible(src) and mining.refusal(src) == ""
    assert not mining.mines(src, "")
    assert mining.mines(src, ON)
    assert not mining.mines(src, '{"mine_decisions": false}')
    # A caller that reads no controls never takes it for a source that mines.
    assert not mining.served_mines(src)
    assert not mining.mines(dataclasses.replace(src, active=False), ON)


@pytest.mark.parametrize(
    "src",
    [
        dataclasses.replace(_assigned(), access=domain.MIRRORED_ACCESS),
        _native(access=domain.MIRRORED_ACCESS),
    ],
    ids=["assigned", "native"],
)
def test_a_mirrored_source_mines_per_item_by_its_controls_switch(src: KnowledgeSource) -> None:
    """Fails when a mirrored source may not mine, or mines by the switch its row stores,
    which every mirrored source added before it could mine holds on."""
    assert mining.mines_per_item(src) and mining.switch_in_controls(src)
    assert mining.eligible(src) and mining.refusal(src) == ""
    assert mining.mines(src, ON)
    assert not mining.mines(dataclasses.replace(src, mine_decisions=True), "")
    assert not mining.served_mines(dataclasses.replace(src, mine_decisions=True))


@pytest.mark.parametrize(
    ("changes", "per_item", "why"),
    [
        ({"access": domain.OBSERVED_ACCESS}, True, ""),
        ({"access": domain.MIRRORED_ACCESS, "credential_mode": "crawl"}, True, ""),
        ({"access": domain.MIRRORED_ACCESS, "credential_mode": "connected"}, False, None),
        ({"access": domain.NAMESPACE_ACCESS}, False, ""),
    ],
    ids=["observed", "crawl", "connected", "namespace"],
)
def test_per_item_mining_takes_every_mirrored_or_observed_source_but_a_connected_account(
    changes: dict[str, str], per_item: bool, why: str | None
) -> None:
    """Fails when an observed or crawl source may not mine per item, or a person's
    connected account may, or a namespace source's switch moves into its controls."""
    src = _native(**changes)
    assert mining.mines_per_item(src) is per_item
    assert mining.refusal(src) == (mining.CONNECTED_NOT_MINED if why is None else why)
    assert mining.mines(src, ON) is (why is not None)


@pytest.mark.parametrize(
    ("raw", "on"),
    [
        ("", False),
        ("not json", False),
        ("[true]", False),
        ('{"mine_decisions": 1}', False),
        ('{"mine_decisions": false}', False),
        (ON, True),
    ],
)
def test_an_absent_or_unreadable_switch_reads_off(raw: str, on: bool) -> None:
    assert mining_switch(raw) is on


def test_a_controls_row_gives_its_mining_options_and_an_unreadable_one_none() -> None:
    """Fails when a source with no controls row, or one that does not decode, reads as
    having mining options: its switch would read from bytes this build cannot judge."""
    from server.knowledge.store.source_controls import controls_row

    src = _assigned()
    controls = dataclasses.replace(
        controls_domain.defaults(src.kind, src.source_id), mining_json=ON
    )
    row = controls_row(src, controls, "", actor="human:ana@acme.com", version=1)
    of = {"kind": src.kind, "source_id": src.source_id}
    assert controls_domain.mining_json_of(row, **of) == ON
    assert controls_domain.mining_json_of(None, **of) == ""
    assert controls_domain.mining_json_of({**row, "retention_scope": "nonsense"}, **of) == ""


@pytest.mark.parametrize(
    ("raw", "quiet"),
    [
        ("", 21_600),
        ('{"quiet_period_s": 600}', 600),
        ('{"quiet_period_s": 0}', 0),
        ('{"quiet_period_s": -1}', 21_600),
        ('{"quiet_period_s": true}', 21_600),
        ('{"quiet_period_s": "600"}', 21_600),
    ],
)
def test_a_source_s_quiet_period_is_its_own_else_the_deployment_s(raw: str, quiet: int) -> None:
    assert MiningOptions.parse(raw).quiet_s(21_600) == quiet


@pytest.mark.parametrize("origin", sorted(mining.THREAD_ORIGINS))
def test_a_thread_is_ripe_its_quiet_period_after_its_last_message(origin: str) -> None:
    assert mining.ripe_at(T0, origin, 3600) == T0 + timedelta(hours=1)
    assert mining.ripe_at(T0, origin, 0) == T0


@pytest.mark.parametrize("origin", ["document", "meeting"])
def test_anything_else_is_ripe_at_once(origin: str) -> None:
    assert mining.ripe_at(T0, origin, 3600) == T0


@pytest.mark.parametrize(
    ("meta", "origin"),
    [
        ({"source_kind": "slack", "source_item_type": "slack_thread"}, "chat"),
        ({"source_item_type": "email_thread"}, "email"),
        ({"source_item_type": "issue_thread"}, "issue"),
        ({"ingested_format": "transcript"}, "meeting"),
        ({"source_item_type": "other_document"}, "document"),
    ],
)
def test_a_document_s_origin_tells_threads_apart(meta: dict[str, str], origin: str) -> None:
    assert mining.origin_of_doc(meta) == origin


@pytest.mark.parametrize(
    ("meta", "machine"),
    [
        ({"author_kind": "bot"}, True),
        ({"author_kind": "agent"}, True),
        ({"author_kind": "human"}, False),
        ({"author_kind": ""}, False),
        # A meeting's summary reads as an ordinary document by its item type: its format
        # alone marks it.
        ({"ingested_format": SUMMARY_FORMAT, "source_item_type": "other_document"}, True),
        ({"ingested_format": "pdf"}, False),
    ],
)
def test_a_machine_authored_document_is_told_by_its_author_or_its_format(
    meta: dict[str, str], machine: bool
) -> None:
    assert mining.machine_authored(meta) is machine


def test_a_document_is_mined_at_its_revision_and_text() -> None:
    assert mining.mined_revision({"source_revision": "r1"}) == "r1"
    assert mining.mined_revision({"source_revision": "r1", "text_sha256": "ab"}) == "r1@ab"
    assert mining.mined_revision({"tags": ["source:decks"], "revision": 3}) == ""


def test_an_upload_is_mined_at_its_stored_text_unless_it_records_its_own_revision() -> None:
    """Fails when an upload, which records no source revision, reads one revision for
    every text it is written with, or a new revision for the same text; a row stored
    without the hash of its text is mined at its revision."""
    head = {"tags": ["meeting"], "revision": 3, "content_sha256": "ab"}
    assert mining.mined_revision(head) == "ab"
    assert mining.mined_revision({**head, "revision": 4}) == "ab"
    assert mining.mined_revision({**head, "content_sha256": "cd"}) == "cd"
    assert mining.mined_revision({**head, "content_sha256": ""}) == "3"
    assert mining.mined_revision({**head, "source_revision": "v9"}) == "v9"
    assert mining.mined_revision({**head, "actor": domain.REPO_DOCUMENTS_ACTOR}) == ""


PERSON = "human:ana@acme.com"


def test_an_upload_is_a_document_no_source_and_no_owning_writer_wrote() -> None:
    """Fails when a source's copy, or a repository's Markdown file or a live source's
    schema card, which carry no `source:` tag, reads as an upload."""
    assert mining.is_upload([], PERSON) and mining.is_upload(["meeting", "q3"], PERSON)
    assert mining.is_upload(["meeting"], "process:ci-bot")
    assert not mining.is_upload(["meeting", "source:decks"], PERSON)
    repo_file = ["source-kind:repo_file", "repo:r1"]
    assert not mining.is_upload(repo_file, domain.REPO_DOCUMENTS_ACTOR)
    assert not mining.is_upload([], domain.LIVE_CARDS_ACTOR)
    assert not mining.is_upload([], domain.SYNC_WORKER_ACTOR)


def test_a_namespace_s_uploads_are_a_source_no_check_admits() -> None:
    """Fails when the uploads' id differs between processes, matches another namespace's
    or could be a registered source's, or when a source check (the native and assigned
    switches, `eligible`) reads the uploads as a source of its own."""
    src = mining.uploads_source("acme", "docs")
    assert src.source_id == mining.uploads_source_id("acme", "docs")
    assert mining.uploads_source_id("acme", "docs") == mining.uploads_source_id("acme", "docs")
    others = {mining.uploads_source_id("acme", "notes"), mining.uploads_source_id("globex", "docs")}
    assert src.source_id not in others and len(others) == 2
    assert mining.is_uploads_source(src) and not mining.is_uploads_source(_native())
    assert not domain.served(src) and not domain.is_assigned(src)
    assert not mining.eligible(src) and not mining.mines(src, ON)
    assert mining.may_be_uploads_id(src.source_id)
    for registered in ("00000000-0000-4000-8000-0000000000d1", "id-decks", ""):
        assert not mining.may_be_uploads_id(registered)
    assert mining.uploads_label("docs") == "Uploaded files in docs"


def test_a_document_is_said_at_its_last_message_else_its_own_times() -> None:
    written = T0 + timedelta(days=3)
    modified = {"source_modified_at": "2026-12-02T09:00:00Z"}
    created = {"source_created_at": "2026-11-30T09:00:00Z"}
    assert mining.said_at_of({**modified, **created}, T0, written) == T0
    assert mining.said_at_of({**modified, **created}, None, written) == T0 + timedelta(days=1)
    assert mining.said_at_of(created, None, written) == T0 - timedelta(days=1)
    assert mining.said_at_of({}, None, written) == written


def test_a_wait_doubles_to_its_cap() -> None:
    assert [mining.wait_s(n) for n in range(7)] == [60, 120, 240, 480, 960, 1800, 1800]
    assert mining.wait_s(65_535) == 1800
