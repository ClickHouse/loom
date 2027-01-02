"""`loom knowledge source inspect|check`: the request each sends, the lines its text form
prints, what stays on standard error, and its exit code."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest

from server.cli import knowledge_source_inspect as inspect_cli
from server.knowledge.api.models_archive_import import KnowledgeSourceArchiveImport
from server.knowledge.api.models_knowledge import DocumentChecksHeld
from server.knowledge.api.models_sources import (
    KnowledgeSourceAccessRule,
    KnowledgeSourceAssignment,
    KnowledgeSourceCheckOutput,
    KnowledgeSourceDocument,
    KnowledgeSourceExclusion,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceMiningView,
    KnowledgeSourceRevocation,
    KnowledgeSourceSync,
    KnowledgeSourceUnshare,
    KnowledgeSourceWorker,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.store.sources import DOCUMENTS_LIMIT
from tests.unit.knowledge_source_cli import answer_every_call, run_source
from tests.unit.test_cli_knowledge_source import RECORD_RESULTS

SCOPE = ["--namespace", "docs", "--org", "acme"]
INSPECT = ["inspect", *SCOPE, "--name", "notes"]
CHECK = ["check", *SCOPE, "--name", "decks"]
DIGEST = "ab" * 32
PREFIX = "source-doc:11111111-2222-4333-8444-555555555555:"
EXCLUDED = PREFIX + "cd" * 32
PRIVATE = "This answer holds text from a private source."
HELD = (
    "HELD notes: 12 of 40 documents are no longer listed and were not retired. Check the "
    "source, then accept the loss: loom knowledge source sync-now --namespace docs "
    "--name notes --accept-absent --server-url http://x --org acme"
)
# A newline, a carriage return, an escape, a tab, a C1 control and the two Unicode
# separators, and the line a terminal may print for them.
HOSTILE = "Tide\ntables\r\x1b[2Jlamp\troom\x9bK\u2028log\u2029book"
CALMED = "Tide tables  [2Jlamp room K log book"


def _assigned(**changed: Any) -> dict[str, Any]:
    """An assigned source that holds a retirement, as its registrant is answered it:
    every field not named here is the server's default."""
    sync = KnowledgeSourceSync(
        status="failed",
        reason="rate_limited",
        last_full_at="2026-03-01T08:00:00+00:00",
        absent_held=12,
        copies=40,
        copies_withheld_at="2026-03-08T08:00:00+00:00",
        copies_delete_at="2026-03-15T08:00:00+00:00",
        verified_gap_seconds=129600,
        outside_bound="withhold",
        next_due_at="2026-03-01T12:30:00+00:00",
    )
    fields: dict[str, Any] = {
        "name": "notes",
        "kind": "mcp",
        "credential_mode": "worker",
        "created_at": "2026-01-05T09:00:00+00:00",
        "worker_subject": "sa:fleet:scout",
        "reader": "pages",
        "managed_by": "sa:host-control",
        "max_documents": 2000,
        "uri_prefix": PREFIX,
        "access_rule": KnowledgeSourceAccessRule(
            reader_policy="collection_wide", stores_copy=True, later_matches=True
        ),
        "sync": sync,
        "assignment": KnowledgeSourceAssignment(
            ref="notes-1",
            generation=3,
            profile_digest=DIGEST,
            selection="listed",
            changed_since=True,
        ),
        "items": [{"id": "page-1"}],
        "exclusions": [KnowledgeSourceExclusion(source_uri=EXCLUDED, title="Old handbook")],
    }
    return KnowledgeSourceInspectOutput(**(fields | changed)).model_dump(mode="json")


def _plain(**changed: Any) -> dict[str, Any]:
    """A source with nothing but a name and a kind, as the server dumps it."""
    fields = {"name": "decks", "kind": "gdrive"} | changed
    return KnowledgeSourceInspectOutput(**fields).model_dump(mode="json")


def _documents(count: int) -> list[KnowledgeSourceDocument]:
    return [
        KnowledgeSourceDocument(
            source_uri=f"drive/{n}.md", title=f"Deck {n}", ingested_at="2026-02-01T00:00:00+00:00"
        )
        for n in range(count)
    ]


def _shown(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, Any],
    argv: list[str] = INSPECT,
) -> list[str]:
    """The lines a 200 answer prints on standard output."""
    answer_every_call(monkeypatch, 200, answer)
    assert run_source(argv) == 0
    return capsys.readouterr().out.split("\n")[:-1]


def test_inspect_prints_each_section_of_an_assigned_source(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the request carries more than the scope and the name, when a line of
    the source's settings, rule, sync state, assignment, items or exclusions is missing,
    reordered or worded otherwise, when a default the server dumps (an empty text, a
    zero, an empty list, `silent: false`, `config`) prints a line, or when the held
    retirement is not named on standard error."""
    sent = answer_every_call(monkeypatch, 200, _assigned())
    assert run_source(INSPECT) == 0
    assert sent == [
        {"op": "knowledge.source.inspect", "org": "acme", "namespace": "docs", "name": "notes"}
    ]
    printed = capsys.readouterr()
    assert printed.out.split("\n") == [
        "name: notes",
        "kind: mcp",
        "credential_mode: worker",
        "owned_by_caller: no",
        "paused: no",
        "access: namespace",
        "created_at: 2026-01-05T09:00:00+00:00",
        "worker_subject: sa:fleet:scout",
        "reader: pages",
        "managed_by: sa:host-control",
        "max_documents: 2000",
        f"uri_prefix: {PREFIX}",
        "mine_decisions: no",
        "discover_org_wide: no",
        "disclosure: declassify_role",
        "access_rule:",
        "  who_reads: Collection-wide",
        "  reader_policy: collection_wide",
        "  stores_copy: yes",
        "  later_matches: yes",
        "  capped: no",
        "sync:",
        "  status: failed",
        "  reason: rate_limited",
        "  last_full_at: 2026-03-01T08:00:00+00:00",
        "  absent_held: 12",
        "  copies: 40",
        "  copies_withheld_at: 2026-03-08T08:00:00+00:00",
        "  copies_delete_at: 2026-03-15T08:00:00+00:00",
        "  verified_gap_seconds: 129600",
        "  outside_bound: withhold",
        "  next_due_at: 2026-03-01T12:30:00+00:00",
        "assignment:",
        "  ref: notes-1",
        "  generation: 3",
        f"  profile_digest: {DIGEST}",
        "  selection: listed",
        "  changed_since: yes",
        "items: 1",
        '  {"id": "page-1"}',
        "exclusions: 1",
        f"  {EXCLUDED}\tOld handbook",
        "",
    ]
    assert printed.err.splitlines() == [HELD]


def test_the_decisions_mined_from_the_source_print_as_their_blocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the counts of the decisions mined from the source's documents print as
    one JSON object, or when a zero count prints a line."""
    answer = _plain(
        cascade={"retired": 3, "deleted": 0, "kept": 1}, decisions={"unfrozen": 5, "frozen": 0}
    )
    lines = _shown(monkeypatch, capsys, answer)
    assert lines[-5:] == ["cascade:", "  retired: 3", "  kept: 1", "decisions:", "  unfrozen: 5"]


_UNREAD = ["knowledge.source.inspect: label_scope_unread (RuntimeError)"]


@pytest.mark.parametrize(
    ("degraded", "cause"),
    [
        ([], inspect_cli.LABELS_MAY_HIDE),
        (["memory.list: label_scope_unread (RuntimeError)"], inspect_cli.LABELS_MAY_HIDE),
        (_UNREAD, inspect_cli.LABELS_UNREAD),
    ],
    ids=["labels", "another_op_unread", "labels_unread"],
)
def test_counts_withheld_print_as_one_line_with_their_cause(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    degraded: list[str],
    cause: str,
) -> None:
    """Fails when an answer whose counts over every document of the namespace were
    withheld from its caller (`counts_withheld`) prints no line saying so, gives labels as
    the cause where `degraded` notes this op's labels as unread (or the reverse, or takes
    another op's note for this one's), names a block the caller may never be answered, or
    prints the flag as a bare field. The decision counts, which the server counts over the
    rows the caller is served, still print."""
    answer = _plain(cascade={"retired": 2, "deleted": 0, "kept": 1}, counts_withheld=True)
    lines = _shown(monkeypatch, capsys, {**answer, "degraded": degraded})
    assert f"counts over every document of the namespace: not shown ({cause})" in lines
    assert not any("retirements" in line for line in lines)
    assert not any(line.startswith("counts_withheld") for line in lines)
    assert any(line.startswith("cascade") for line in lines)


def test_an_answer_whose_labels_were_unread_gives_one_cause_in_its_mining_line_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an answer whose labels could not be read prints a mining line that
    gives the other cause, so the two lines disagree."""
    view = KnowledgeSourceMiningView(mine_decisions=True, origin="document")
    answer = {**_plain(mining=view, counts_withheld=True), "degraded": _UNREAD}
    lines = _shown(monkeypatch, capsys, answer)
    assert inspect_cli.MINING_WITHHELD_UNREAD in lines
    assert inspect_cli.MINING_WITHHELD not in lines
    assert not any(inspect_cli.LABELS_MAY_HIDE in line for line in lines)


def test_a_per_item_source_s_mining_line_gives_its_own_cause_over_unread_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a mirrored source's answer whose labels could not be read gives the
    labels as the cause of its withheld mining counts: no caller is shown them, whatever
    its labels."""
    view = KnowledgeSourceMiningView(mine_decisions=True, origin="document")
    answer = {**_plain(mining=view, access="mirrored", counts_withheld=True), "degraded": _UNREAD}
    lines = _shown(monkeypatch, capsys, answer)
    assert inspect_cli.MINING_PER_ITEM_WITHHELD in lines
    assert inspect_cli.MINING_WITHHELD_UNREAD not in lines


def test_an_answer_that_showed_every_count_prints_no_withheld_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an answer whose counts were shown prints the withheld line."""
    lines = _shown(monkeypatch, capsys, _plain())
    assert not any(line.startswith("counts over every document") for line in lines)


def test_a_chat_source_s_archive_imports_print_a_row_each(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the jobs inspect answers a namespace admin print nothing, as they did
    while the text form printed no list of objects, or when a row leaves out the job's id,
    state, error, pause reason or creation time, the ids `import-archive --job`, `--cancel`
    and `--undo` take."""
    running, refused = "ai_" + "1" * 24, "ai_" + "2" * 24
    jobs = [
        KnowledgeSourceArchiveImport(
            job_id=running,
            state="running",
            paused_reason="screen_unavailable",
            created_at="2026-12-20T09:00:00+00:00",
        ),
        KnowledgeSourceArchiveImport(
            job_id=refused,
            state="refused",
            error="archive_unreadable",
            error_reason="bad_zip",
            created_at="2026-12-19T09:00:00+00:00",
        ),
    ]
    lines = _shown(monkeypatch, capsys, _plain(kind="slack", archive_imports=jobs))
    assert lines[-3:] == [
        "archive_imports: 2",
        f"  {running}\trunning\t\tscreen_unavailable\t2026-12-20T09:00:00+00:00",
        f"  {refused}\trefused\tarchive_unreadable\t\t2026-12-19T09:00:00+00:00",
    ]
    # A caller below namespace admin is answered no job, and an older server no list.
    assert not [line for line in _shown(monkeypatch, capsys, _plain()) if "archive" in line]


def test_an_admin_s_declared_rate_and_budget_print_as_their_blocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = _plain(
        rate_budget={"declared_rps": 0.5, "classes": {"users.info": 1.0}},
        rate={
            "state": "paused",
            "declared_rps": 0.5,
            "rate_rps": 0.5,
            "paused_until": "2026-03-02T12:01:30+00:00",
            "rate_limited_24h": 2,
        },
    )
    lines = _shown(monkeypatch, capsys, answer)
    assert lines[-9:] == [
        "rate_budget:",
        "  declared_rps: 0.5",
        '  classes: {"users.info": 1.0}',
        "rate:",
        "  state: paused",
        "  declared_rps: 0.5",
        "  rate_rps: 0.5",
        "  paused_until: 2026-03-02T12:01:30+00:00",
        "  rate_limited_24h: 2",
    ]


def test_an_admin_s_retirements_print_as_their_block(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the retirements print as one JSON object, a count is not named by its
    mechanism and its cause in words, a record of no mechanism is not marked, a digest
    prints whole, or an answer with no retirement prints none."""
    at = "2026-12-01T09:30:00+00:00"
    retirements = {
        "days": 30,
        "counts": [
            {"mechanism": "", "cause": "retention", "count": 1, "last_at": at},
            {"mechanism": "listing", "cause": "store_retired", "count": 3, "last_at": at},
        ],
        "last_listing": {
            "at": at,
            "pass_id": "p_1",
            "listing_count": 40,
            "listing_digest": "cd" * 32,
            "profile_digest": "",
            "retired": 3,
        },
    }
    lines = _shown(monkeypatch, capsys, _plain(retirements=retirements))
    assert lines[-4:] == [
        "retirements (30 days):",
        f"  -\tretention passed\t1\tlast {at}",
        f"  listing\tgone from Google Drive\t3\tlast {at}",
        f"last listing: {at}, 40 items listed, digest cdcdcdcd, profile -, 3 retired",
    ]
    quiet = _shown(monkeypatch, capsys, _plain(retirements={"days": 30}))
    assert quiet[-2:] == ["retirements (30 days):", "  none"]
    assert not any("retirements" in line for line in _shown(monkeypatch, capsys, _plain()))


def test_an_admin_s_profile_prints_its_counts_and_never_its_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a rule's field, template or relation reaches the text output, when the
    edge switches are not named, or when an answer without a profile prints a block."""
    profile = SourceProfile(
        person_edges=True,
        links=[
            {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"},
            {"id": "parent", "field": "parent_secret", "relation": "child_of"},
        ],
        trust=[{"id": "own", "field": "fixed_by"}],
        extractors=[{"default": "url_references"}],
        container={"pattern": "(?P<team_secret>[a-z]+)/", "prefix": "kb://{team_secret}/"},
    )
    lines = _shown(monkeypatch, capsys, _plain(profile=profile, profile_version=3))
    assert lines[-8:] == [
        "profile: version 3",
        "  links: 2 rules",
        "  trust: 1 rule",
        "  extractors: 1 rule",
        "  container: set",
        "  link_edges: on",
        "  person_edges: on",
        "  full profile: --json",
    ]
    assert not any("team_secret" in line for line in lines)
    assert not any("parent_secret" in line for line in lines)
    assert not any("profile" in line for line in _shown(monkeypatch, capsys, _plain()))
    bare = _shown(monkeypatch, capsys, _plain(profile=SourceProfile(), profile_version=1))
    assert "  container: none" in bare and "  extractors: 0 rules" not in bare


def test_a_source_s_decision_mining_prints_the_card_s_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the view prints as its raw fields rather than the lines the source card
    prints (`sdk/testdata/mining_view_lines.json`), or an answer without it prints a block."""
    view = KnowledgeSourceMiningView(
        origin="issue",
        default_reason="origin_not_listed",
        daily_budget_usd=25.0,
        quiet_period_s=21_600,
    )
    lines = _shown(monkeypatch, capsys, _plain(kind="linear", mining=view))
    assert lines[-5:] == [
        "Decision mining: off. Off by default: issue sources are not mined until their decision "
        "quality check passes.",
        "Mines everything",
        "Daily budget: $25 (deployment default)",
        "Spent today (UTC): $0",
        "Quiet period: 6 h (deployment default)",
    ]
    assert not any(line.startswith("mining:") for line in lines)
    never = KnowledgeSourceMiningView(not_mined="Decisions are mined only from a source shown.")
    lines = _shown(monkeypatch, capsys, _plain(mining=never))
    assert lines[-1] == "Decision mining: not mined. Decisions are mined only from a source shown."
    assert not any("Decision mining" in line for line in _shown(monkeypatch, capsys, _plain()))


def test_a_source_whose_counts_were_withheld_prints_no_mining_count_or_spend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A caller whose labels may hide a document of the namespace is answered the mining
    view's counts, spend and backfill as 0 and false (`counts_withheld`). Fails when they
    print as a real spend of $0 or a queue, or the line that says they are not shown is
    missing; or a source whose counts were answered prints that line."""
    view = KnowledgeSourceMiningView(
        mine_decisions=True,
        origin="document",
        default_reason="set_by_admin",
        daily_budget_usd=10.0,
        daily_budget_default=False,
    )
    lines = _shown(monkeypatch, capsys, _plain(mining=view, counts_withheld=True))
    assert lines[-5:] == [
        "Decision mining: on. Set by an admin.",
        inspect_cli.MINING_WITHHELD,
        "Mines everything",
        "Daily budget: $10",
        "Quiet period: none (deployment default)",
    ]
    assert not any(line.startswith("Spent today") for line in lines)
    answered = _shown(monkeypatch, capsys, _plain(mining=view))
    assert "Spent today (UTC): $0" in answered and inspect_cli.MINING_WITHHELD not in answered


@pytest.mark.parametrize("access", ["mirrored", "observed"])
def test_a_per_item_source_prints_no_mining_count_or_spend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], access: str
) -> None:
    """A source whose copies are in a mirror is answered the mining view's counts, spend
    and backfill as 0 and false by every caller, as its turn counts. Fails when they print
    as a real spend of $0 or a queue, an older server's real figures print, or the line
    that says they are not shown, and why, is missing or reads as for withheld labels."""
    view = KnowledgeSourceMiningView(
        mine_decisions=True,
        origin="document",
        default_reason="set_by_admin",
        daily_budget_usd=10.0,
        daily_budget_default=False,
    )
    lines = _shown(monkeypatch, capsys, _plain(mining=view, access=access))
    assert lines[-5:] == [
        "Decision mining: on. Set by an admin.",
        inspect_cli.MINING_PER_ITEM_WITHHELD,
        "Mines everything",
        "Daily budget: $10",
        "Quiet period: none (deployment default)",
    ]
    assert not any(line.startswith("Spent today") for line in lines)
    # An older server answers the figures it counted: none of them prints either.
    counted = view.model_copy(
        update={"queued": 3, "pending": 5, "spent_today_usd": 1.5, "discovering": True}
    )
    assert _shown(monkeypatch, capsys, _plain(mining=counted, access=access)) == lines


def test_an_admin_s_unread_record_prints_under_not_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the unread record prints as one JSON object, a keep-out line names no
    entry or date, a sampled item leaves out its reason, rule or address, a cut sample is
    not said, or an answer with no record prints a block."""
    at = "2026-12-01T09:30:00+00:00"
    items = [
        {
            "reason": "excluded",
            "rule_id": "person",
            "entry_id": "sx_1",
            "created_at": at,
            "count": 2,
        },
        {"reason": "excluded", "rule_id": "person", "entry_id": "sx_2", "count": 1},
        {"reason": "excluded", "rule_id": "r-1", "address": "https://docs.example.com/a"},
    ]
    unread = {
        "listing_id": "pass-1",
        "at": at,
        "counts": {"excluded": 4},
        "uncounted": ["acl_stale"],
        "truncated": True,
        "items": items,
    }
    lines = _shown(monkeypatch, capsys, _plain(unread=unread))
    assert lines[-6:] == [
        f"Not read (listing pass-1, {at}): excluded=4, acl_stale=unknown",
        f"  kept out by a person erasure: entry sx_1, {at}, 2 documents",
        "  kept out by a person erasure: entry sx_2, date unknown, 1 document",
        "  sample: 1",
        "    excluded\tr-1\thttps://docs.example.com/a",
        "  the sample leaves out some of the items not read",
    ]
    assert not any("unread" in line for line in lines)
    assert not any("Not read" in line for line in _shown(monkeypatch, capsys, _plain()))
    # A record only platform admins are shown is one line, never "none".
    private = {"listing_id": "", "at": "", "counts": {}, "private_only": True}
    lines = _shown(monkeypatch, capsys, _plain(unread=private))
    assert lines[-1] == "Not read: not shown: every item of the source is private"


def test_a_list_prints_its_first_50_rows_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a list of 50 rows says it was cut, when a longer one prints more than
    50 rows or does not count the rest, when the header counts the printed rows only,
    when 200 answered documents read as the whole source, when a row is not its cells
    joined by tabs with the trailing empty ones dropped, or when a row that is no object
    is printed or counted."""
    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(50)))
    section = lines[lines.index("documents: 50") :]
    assert section[1] == "  drive/0.md\tDeck 0\t2026-02-01T00:00:00+00:00"
    assert len(section) == 51 and section[-1].startswith("  drive/49.md\t")

    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(51)))
    section = lines[lines.index("documents: 51") :]
    assert len(section) == 52 and section[-2:] == [
        "  drive/49.md\tDeck 49\t2026-02-01T00:00:00+00:00",
        "  and 1 more",
    ]

    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(200)))
    section = lines[lines.index("documents: 200") :]
    assert len(section) == 53 and section[-2:] == [
        "  and 150 more",
        "  the answer holds the 200 ingested last; the source may hold more",
    ]
    lines = _shown(monkeypatch, capsys, _plain(documents=_documents(199)))
    assert lines[-1] == "  and 149 more"

    excluded = [KnowledgeSourceExclusion(source_uri=f"drive/{n}.md") for n in range(51)]
    lines = _shown(monkeypatch, capsys, _plain(exclusions=excluded))
    section = lines[lines.index("exclusions: 51") :]
    assert section[1] == "  drive/0.md" and section[-2:] == ["  drive/49.md", "  and 1 more"]

    rows = [
        {"source_uri": "drive/a.md", "ingested_at": "2026-02-01T00:00:00+00:00"},
        "drive/b.md",
        {"source_uri": "drive/c.md", "title": "", "ingested_at": ""},
    ]
    lines = _shown(monkeypatch, capsys, {"name": "decks", "documents": rows})
    assert lines == [
        "name: decks",
        "documents: 2",
        "  drive/a.md\t\t2026-02-01T00:00:00+00:00",
        "  drive/c.md",
    ]


def test_a_value_that_is_empty_absent_or_zero_prints_no_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an empty, null or zero default the server dumps prints a line or a
    `sync:` header, when `silent` or a withheld count of 0 is dropped, when `false`
    outside `sync` prints nothing, when a field a newer server adds is not printed, or
    when `config` or `mirrored` prints a line."""
    assert _shown(monkeypatch, capsys, {"name": "decks", "kind": "gdrive"}) == [
        "name: decks",
        "kind: gdrive",
    ]
    defaults = [
        "name: decks",
        "kind: gdrive",
        "credential_mode: shared",
        "owned_by_caller: no",
        "paused: no",
        "access: namespace",
        "mine_decisions: no",
        "discover_org_wide: no",
    ]
    # The server answers every source's disclosure option, whose default is a word: it
    # prints after the identity fields and before the blocks.
    disclosure = "disclosure: declassify_role"
    # The empty `sync` a caller without the source's details is answered holds
    # `silent: false`: it prints no header.
    assert _shown(monkeypatch, capsys, _plain()) == [*defaults, disclosure]
    silent = _plain(sync=KnowledgeSourceSync(silent=True))
    assert _shown(monkeypatch, capsys, silent) == [*defaults, disclosure, "sync:", "  silent: yes"]
    # 0 withheld copies is a withheld source that holds none; null is one not withheld.
    withheld = _plain(sync=KnowledgeSourceSync(copies_withheld=0))
    assert _shown(monkeypatch, capsys, withheld) == [
        *defaults,
        disclosure,
        "sync:",
        "  copies_withheld: 0",
    ]

    # `identity_stream: false` is every source whose worker reads no users and groups.
    streamed = _plain(identity_stream=True, identity_kind="employee")
    assert _shown(monkeypatch, capsys, streamed) == [
        *defaults,
        "identity_stream: yes",
        "identity_kind: employee",
        disclosure,
    ]
    rule = KnowledgeSourceAccessRule(reader_policy="unavailable", stores_copy=False)
    assert _shown(monkeypatch, capsys, _plain(access_rule=rule)) == [
        *defaults,
        disclosure,
        "access_rule:",
        "  who_reads: Nobody for now",
        "  reader_policy: unavailable",
        "  stores_copy: no",
        "  capped: no",
    ]
    rule = KnowledgeSourceAccessRule(
        reader_policy="presenters_listed",
        stores_copy=True,
        limits=["enumeration_incomplete", "single_presenter_items_held"],
    )
    assert _shown(monkeypatch, capsys, _plain(access_rule=rule)) == [
        *defaults,
        disclosure,
        "access_rule:",
        "  who_reads: Observed",
        "  reader_policy: presenters_listed",
        "  stores_copy: yes",
        "  limits: enumeration_incomplete, single_presenter_items_held",
        "  capped: no",
    ]

    newer = {
        "mirrored": True,
        "name": "decks",
        "config": {"folder_ids": ["1Ab"]},
        "listing_mode": "paged",
        "retries": 2,
        "labels": {"team": "sales"},
        "nothing": None,
        "pairs": [["a", 1]],
    }
    assert _shown(monkeypatch, capsys, newer) == [
        "name: decks",
        "listing_mode: paged",
        "retries: 2",
        'labels: {"team": "sales"}',
    ]


@pytest.mark.parametrize(
    ("argv", "answer", "waiting"),
    [
        (INSPECT, _assigned(), [HELD]),
        (CHECK, KnowledgeSourceCheckOutput(name="decks").model_dump(mode="json"), []),
    ],
)
def test_what_the_answer_is_missing_goes_to_standard_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    answer: dict[str, Any],
    waiting: list[str],
) -> None:
    """Fails when a field the server did not apply or a note of a partial read prints
    among the answer's own lines, is not on standard error after the held retirement, is
    worded otherwise than the SDK package's commands word it, can break its line, or is
    printed beside the JSON, or when the server's guess for a field is left out."""
    from loom.cli_output import notes

    transport = ("ignored_args", "did_you_mean", "degraded")
    missing = {"ignored_args": ["nam"], "degraded": ["knowledge: mirror_unread", "titles: cut"]}
    answer_every_call(monkeypatch, 200, answer | missing)
    assert run_source(argv) == 0
    printed = capsys.readouterr()
    assert not any(line.startswith(transport) for line in printed.out.splitlines())
    assert printed.err.splitlines() == [
        *waiting,
        "not applied by the server: nam",
        "degraded: knowledge: mirror_unread",
        "degraded: titles: cut",
    ]
    assert printed.err.splitlines()[len(waiting) :] == notes(answer | missing)

    guessed = {"ignored_args": ["nam"], "did_you_mean": {"nam": "name"}}
    guessed |= {"degraded": ["titles:\ncut"]}
    answer_every_call(monkeypatch, 200, answer | guessed)
    assert run_source(argv) == 0
    printed = capsys.readouterr()
    assert not any(line.startswith(transport) for line in printed.out.splitlines())
    assert printed.err.splitlines()[len(waiting) :] == [
        "not applied by the server: nam (did you mean name?)",
        "degraded: titles:\\ncut",
    ]
    assert printed.err.splitlines()[len(waiting) :] == notes(answer | guessed)

    answer_every_call(monkeypatch, 200, answer | missing)
    assert run_source([*argv, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer | missing
    assert printed.err.splitlines() == waiting


@pytest.mark.parametrize(
    ("argv", "answer"),
    [
        (INSPECT, {"mirrored": True, "name": "notes", "kind": "gdrive"}),
        (CHECK, {"mirrored": True, "name": "decks", "reachable": True}),
    ],
)
def test_a_marked_answer_says_it_holds_private_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    answer: dict[str, Any],
) -> None:
    """Fails when the text form prints the server's mark as a line of the source, or
    does not say on standard error that the answer holds private text, or when the JSON
    form loses the mark or adds the sentence to it."""
    answer_every_call(monkeypatch, 200, answer)
    assert run_source(argv) == 0
    printed = capsys.readouterr()
    assert not any(line.startswith("mirrored") for line in printed.out.splitlines())
    assert printed.out.splitlines()[0] == f"name: {answer['name']}"
    assert printed.err.splitlines()[-1] == PRIVATE
    assert run_source([*argv, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer and printed.err == ""


def test_a_registration_prints_its_worker_block_and_its_resources(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a registration's owner does not read the worker it runs on, its
    account and its selected resources, when the resources print inside the block as
    well, when a source that answers no document prints a `documents` section, or when
    a connected source's permission evidence is not printed."""
    worker, connection = UUID(int=1), UUID(int=2)
    registration = KnowledgeSourceWorker(
        mode="selected_refresh",
        interval_seconds=900,
        resource_count=2,
        worker_id=worker,
        profile_digest=DIGEST,
        connection_id=connection,
        connection_generation="7",
        status="ok",
        last_synced_at="2026-02-01T00:00:00+00:00",
        requested_at="",
        hinted_at="",
        resources=["doc:one", "doc:two"],
        source_id=UUID(int=3),
        team_access=False,
    )
    lines = _shown(monkeypatch, capsys, _plain(kind="mcp", worker=registration))
    assert lines[lines.index("worker:") :] == [
        "worker:",
        "  mode: selected_refresh",
        "  interval_seconds: 900",
        "  resource_count: 2",
        f"  worker_id: {worker}",
        f"  profile_digest: {DIGEST}",
        f"  connection_id: {connection}",
        "  connection_generation: 7",
        "  status: ok",
        "  last_synced_at: 2026-02-01T00:00:00+00:00",
        f"  source_id: {UUID(int=3)}",
        "  team_access: no",
        "resources: 2",
        "  doc:one",
        "  doc:two",
    ]
    assert not any(line.startswith("documents") for line in lines)

    connected = _plain(credential_mode="connected", permission_evidence="stale")
    assert "permission_evidence: stale" in _shown(monkeypatch, capsys, connected)


def test_inspect_json_prints_the_answer_whole(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json` drops or rewords a field of the answer, or when the held
    retirement is missing from standard error or mixed into the JSON."""
    answer = _assigned(documents=_documents(60))
    answer_every_call(monkeypatch, 200, answer)
    assert run_source([*INSPECT, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer
    assert printed.err.splitlines() == [HELD]


def test_files_a_suite_holds_are_named_with_the_command_that_records_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the text form does not name, on standard error, the files a required
    regression suite holds, the ones past the listed ones, and the command that records
    results, or when it prints the held files among the source's own lines."""
    sha = "51" * 32
    held = DocumentChecksHeld(
        source_uri="drive/refunds.md",
        suite="finance",
        revision=3,
        state="missing",
        content_sha256=sha,
    )
    sync = KnowledgeSourceSync(status="ok", checks_held=[held], checks_held_total=4)
    answer_every_call(monkeypatch, 200, _plain(name="notes", sync=sync))
    assert run_source(INSPECT) == 0
    printed = capsys.readouterr()
    assert printed.err.splitlines() == [
        "notes: 4 file(s) held by a required regression suite",
        f"  drive/refunds.md  {sha}  suite finance revision 3  missing",
        "  and 3 more",
        RECORD_RESULTS,
    ]
    sync_lines = printed.out[printed.out.index("sync:") :].splitlines()
    assert sync_lines == ["sync:", "  status: ok", "  checks_held_total: 4"]


def test_a_revocation_purge_prints_as_one_line_of_sync(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the purge a credential revocation started prints as JSON, or when its
    due time, its end, the copies a hold defers or the holds go unsaid, or when a done
    purge whose counts the server withheld does not say so."""
    times = {"learned_at": "2026-04-01T09:00:00+00:00", "due_by": "2026-04-01T10:00:00+00:00"}

    def line(**fields: Any) -> str:
        sync = KnowledgeSourceSync(revocation=KnowledgeSourceRevocation(**(times | fields)))
        return _shown(monkeypatch, capsys, _plain(sync=sync))[-1]

    assert line(state="pending") == "  revocation: purging, due 2026-04-01T10:00:00+00:00"
    done = {"state": "done", "done_at": "2026-04-01T09:40:00+00:00", "removed": 12, "purged": 12}
    assert line(**done) == "  revocation: purged 2026-04-01T09:40:00+00:00"
    held = line(**(done | {"removed": 14}), deferred=2, hold_ids=["H-3", "H-7"])
    assert held == "  revocation: purged 2026-04-01T09:40:00+00:00, 2 deferred by H-3, H-7"
    # A caller with a principal is answered no count and no hold.
    withheld = {"state": "done", "done_at": "2026-04-01T09:40:00+00:00"}
    assert line(**withheld) == "  revocation: purged 2026-04-01T09:40:00+00:00, counts withheld"
    assert line(state="not_rolling") == "  revocation: not rolling"
    assert line(state="cancelled") == "  revocation: cancelled"
    # A state a newer server adds prints as it was sent, never as another state, and an
    # answer without one claims none.
    assert inspect_cli._revocation({**times, "state": "superseded"}) == "superseded"
    assert inspect_cli._revocation(times) == ""
    assert inspect_cli._revocation({**times, "deferred": 2}) == "2 deferred"


def test_an_unshare_bound_prints_in_hours_and_minutes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a page store source's unshare bound prints as JSON or in seconds, or when
    the last id pass's age, the smallest bound it holds and what sets it, the pages left to
    a later pass or those retired past the bound go unsaid."""

    def line(**fields: Any) -> str:
        unshare = KnowledgeSourceUnshare(**({"bound_s": 7200, "pages": 50_000} | fields))
        return _shown(monkeypatch, capsys, _plain(sync=KnowledgeSourceSync(unshare=unshare)))[-1]

    assert line(pass_age_s=720, smallest_bound_s=4200) == (
        "  unshare: bound 2 h · last id pass 12 min ago · smallest it holds: 1 h 10 min"
        " (sync turns)"
    )
    assert line(smallest_bound_s=9600, binds="rate") == (
        "  unshare: bound 2 h · no id pass yet · smallest it holds: 2 h 40 min (rate budget)"
    )
    assert line(bound_s=9000, pass_age_s=30, deferred=2, missed=3) == (
        "  unshare: bound 2 h 30 min · last id pass 30 s ago · 2 left to a later pass"
        " · 3 retired past the bound"
    )


def test_text_a_source_sent_stays_on_its_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a title or a summary the source sent can break its line, move the
    cursor or start an escape sequence in a document row, an exclusion row, a probe's
    summary or a sampled title."""
    answer = _plain(
        documents=[KnowledgeSourceDocument(source_uri="drive/a.md", title=HOSTILE)],
        exclusions=[KnowledgeSourceExclusion(source_uri="drive/b.md", title=HOSTILE)],
    )
    lines = _shown(monkeypatch, capsys, answer)
    assert lines[-4:] == [
        "documents: 1",
        f"  drive/a.md\t{CALMED}",
        "exclusions: 1",
        f"  drive/b.md\t{CALMED}",
    ]
    # A field a newer server adds is printed by its name, which is the server's text too.
    assert _shown(monkeypatch, capsys, {"name": "decks", "odd\nkey": HOSTILE}) == [
        "name: decks",
        f"odd key: {CALMED}",
    ]
    probe = KnowledgeSourceCheckOutput(name="decks", summary=HOSTILE, sample=[HOSTILE])
    lines = _shown(monkeypatch, capsys, probe.model_dump(mode="json"), CHECK)
    assert lines == [
        "name: decks",
        "reachable: yes",
        "more: no",
        "sampled: no",
        f"summary: {CALMED}",
        "sample: 1",
        f"  {CALMED}",
    ]


def test_a_refused_inspect_prints_the_code_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a name the namespace lacks exits 0, prints a line on standard output,
    or loses the refusal's code."""
    refusal = {"detail": {"code": "SOURCE_NOT_FOUND", "message": "no document source 'notes'"}}
    answer_every_call(monkeypatch, 404, refusal)
    assert run_source(INSPECT) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.splitlines() == [
        "knowledge.source.inspect → HTTP 404 SOURCE_NOT_FOUND: no document source 'notes'"
    ]


def test_check_prints_the_probe_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the request carries more than the scope and the name, when a field of
    the probe is missing or reordered, when the sampled titles are not one a row, or
    when a reached source does not exit 0."""
    titles = ["Pricing", "Roadmap", "Launch plan", "Renewals", "Hiring"]
    probe = KnowledgeSourceCheckOutput(
        name="decks",
        documents=120,
        more=True,
        sample=titles,
        checked=20,
        sampled=True,
        summary="120+ documents listed",
        checked_at="2026-03-01T08:00:00+00:00",
    ).model_dump(mode="json")
    sent = answer_every_call(monkeypatch, 200, probe)
    assert run_source(CHECK) == 0
    assert sent == [
        {"op": "knowledge.source.check", "org": "acme", "namespace": "docs", "name": "decks"}
    ]
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "name: decks",
        "reachable: yes",
        "documents: 120",
        "more: yes",
        "checked: 20",
        "sampled: yes",
        "summary: 120+ documents listed",
        "checked_at: 2026-03-01T08:00:00+00:00",
        "sample: 5",
        *(f"  {title}" for title in titles),
    ]
    assert printed.err == ""
    assert run_source([*CHECK, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == probe and printed.err == ""


def test_check_words_an_estimated_count_of_people_in_its_summary_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `users_estimated` prints a line of its own in the text form, which the
    summary's "about" says, or is missing from the JSON form."""
    summary = (
        "reads the meetings of about 9000 people; 12 documents in the newest month of the "
        "first of them"
    )
    probe = KnowledgeSourceCheckOutput(
        name="decks",
        documents=12,
        users=9000,
        users_estimated=True,
        summary=summary,
        checked_at="2026-03-01T08:00:00+00:00",
    ).model_dump(mode="json")
    answer_every_call(monkeypatch, 200, probe)
    assert run_source(CHECK) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"summary: {summary}" in lines and "users: 9000" in lines
    assert not any(line.startswith("users_estimated") for line in lines)
    assert run_source([*CHECK, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["users_estimated"] is True


def test_check_prints_its_transcription_projection_as_sentences_after_the_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the projection prints as a `transcription:` line, before a section of
    the text form, or at all in the JSON form, which holds it whole."""
    from tests.unit.test_cli_knowledge_source import DRIVE_LINES, _projection

    probe = KnowledgeSourceCheckOutput(
        name="calls",
        documents=3,
        summary="3 documents listed",
        missing_scopes=[{"feature": "summaries", "scope": "meeting_summary:read"}],
        checked_at="2026-03-01T08:00:00+00:00",
        transcription=_projection(),
    ).model_dump(mode="json")
    answer_every_call(monkeypatch, 200, probe)
    assert run_source(CHECK) == 0
    printed = capsys.readouterr()
    lines = printed.out.splitlines()
    assert lines[-len(DRIVE_LINES) - 2 :] == [
        "missing_scopes: 1",
        "  summaries\tmeeting_summary:read",
        *DRIVE_LINES,
    ]
    assert not any(line.startswith("transcription") for line in lines)
    assert printed.err == ""
    assert run_source([*CHECK, "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == probe and printed.err == ""


def test_check_exits_1_when_the_source_was_not_reached(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a probe that did not reach the source exits 0 in either form, or when
    its answer, the server's reason included, is not on standard output."""
    summary = "credential_invalid: the stored credential no longer opens; rotate it"
    probe = KnowledgeSourceCheckOutput(
        name="decks", reachable=False, summary=summary, checked_at="2026-03-01T08:00:00+00:00"
    ).model_dump(mode="json")
    answer_every_call(monkeypatch, 200, probe)
    assert run_source(CHECK) == 1
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "name: decks",
        "reachable: no",
        "more: no",
        "sampled: no",
        f"summary: {summary}",
        "checked_at: 2026-03-01T08:00:00+00:00",
    ]
    assert printed.err == ""
    assert run_source([*CHECK, "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == probe and printed.err == ""


@pytest.mark.parametrize("reached", [None, "true", 1])
def test_check_exits_1_when_the_answer_does_not_say_it_was_reached(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reached: Any
) -> None:
    """Fails when an answer with no `reachable`, or one that is not the boolean true,
    reads as a reached source in either form."""
    answer = {"name": "decks", "summary": "listed"}
    if reached is not None:
        answer["reachable"] = reached
    answer_every_call(monkeypatch, 200, answer)
    assert run_source(CHECK) == 1
    assert capsys.readouterr().out.splitlines()[0] == "name: decks"
    assert run_source([*CHECK, "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == answer


@pytest.mark.parametrize(
    ("status", "answer", "line"),
    [
        (
            422,
            {"detail": {"code": "SOURCE_WORKER_OWNED", "message": "'notes' is a worker source"}},
            "knowledge.source.check → HTTP 422 SOURCE_WORKER_OWNED: 'notes' is a worker source",
        ),
        (
            403,
            {"detail": {"code": "AUTH_INSUFFICIENT", "message": "an administrator is required"}},
            "knowledge.source.check → HTTP 403 AUTH_INSUFFICIENT: an administrator is required",
        ),
        (
            0,
            {"detail": "URLError: refused"},
            "knowledge.source.check → no Loom answer: URLError: refused",
        ),
    ],
)
@pytest.mark.parametrize("form", [[], ["--json"]])
def test_a_refused_check_prints_the_code_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    answer: dict[str, Any],
    line: str,
    form: list[str],
) -> None:
    """Fails when a refused probe, or one no server answered, exits 0, prints a line on
    standard output, or loses the refusal's code."""
    answer_every_call(monkeypatch, status, answer)
    assert run_source([*CHECK, *form]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.splitlines() == [line]


@pytest.mark.parametrize("command", ["inspect", "check"])
def test_both_commands_need_a_name_and_a_namespace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Fails when a command with no `--name` or no `--namespace` sends a request, or
    does not name the flag left out."""
    sent = answer_every_call(monkeypatch, 200, {"name": "notes"})
    for given, missing in (
        (["--namespace", "docs"], "--name"),
        (["--name", "notes"], "--namespace"),
    ):
        with pytest.raises(SystemExit) as refused:
            run_source([command, *given])
        assert refused.value.code == 2 and sent == []
        assert f"the following arguments are required: {missing}" in capsys.readouterr().err


def test_the_documents_bound_is_the_stores() -> None:
    """Fails when the op answers another number of documents than the command says."""
    assert inspect_cli.DOCUMENTS_ANSWERED == DOCUMENTS_LIMIT


def test_the_confirm_bound_is_the_ops() -> None:
    """Fails when inspect and update name more channels a run than the op confirms."""
    from server.cli.knowledge_source import CONFIRM_CHANNELS
    from server.knowledge.domain.sources import MAX_CONFIRM_CHANNELS

    assert CONFIRM_CHANNELS == MAX_CONFIRM_CHANNELS


def test_the_mining_status_is_the_ops() -> None:
    """Fails when update and inspect look for another status of a channel waiting for the
    mining notice than the op answers."""
    from server.cli.knowledge_source import MINING_PENDING_NOTICE
    from server.knowledge.domain import slack

    assert MINING_PENDING_NOTICE == slack.MINING_PENDING_NOTICE


def test_a_slack_source_prints_its_channels_and_its_window(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.knowledge.api.models_sources import KnowledgeSourceChannel

    read_from = "2026-12-13T10:00:00+00:00"
    channels = [
        KnowledgeSourceChannel(
            id="C0123ABCD",
            name="design",
            read_from=read_from,
            read_floor="2016-12-15",
            oldest_seen="2025-12-13",
            beyond_api_window=25,
        ),
        KnowledgeSourceChannel(
            id="C0123ABCE",
            name="",
            status="channel_private",
            read_from=read_from,
            read_floor="2016-12-15",
        ),
        # A channel of a source of private channels: its copies the caller may read, its
        # access list's state and how its members were read close the row.
        KnowledgeSourceChannel(
            id="G0123ABCF",
            name="roadmap-private",
            read_from=read_from,
            documents=12,
            listing_state="fresh",
            acl_state="ok",
        ),
        # Counted with no copy the caller may read: 0, unlike an uncounted channel's null.
        KnowledgeSourceChannel(id="G0123ABCG", name="roadmap-quiet", documents=0),
    ]
    entry = _plain(kind="slack", channels=channels, backfill_days=3650, read_floor_days=3650)
    lines = _shown(monkeypatch, capsys, entry)
    assert "backfill_days: 3650" in lines and "read_floor_days: 3650" in lines
    at = lines.index("channels: 4")
    assert lines[at + 1 : at + 5] == [
        f"  C0123ABCD\tdesign\tok\t{read_from}\t2016-12-15\t2025-12-13\t25",
        f"  C0123ABCE\t\tchannel_private\t{read_from}\t2016-12-15",
        f"  G0123ABCF\troadmap-private\tok\t{read_from}\t\t\t\t\t12\tfresh\tok",
        "  G0123ABCG\troadmap-quiet\tok\t\t\t\t\t\t0",
    ]
    assert not any(line.startswith("channels:") for line in _shown(monkeypatch, capsys, _plain()))


def test_a_slack_source_names_its_waiting_channels_and_the_command_that_confirms_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import shlex

    from server.cli.knowledge_source import CONFIRM_CHANNELS
    from server.cli.knowledge_source_inspect import SETTLE_UNREAD
    from server.core.hashing import sha256_text
    from server.knowledge.api.models_sources import KnowledgeSourceChannel
    from tests.unit.test_cli_knowledge_source import _command

    since = "2026-12-14T09:00:00+00:00"
    waiting = [
        KnowledgeSourceChannel(
            id=f"C{n:08d}", name=f"eng-{n}", follow="pending_notice", pending_since=since
        )
        for n in range(CONFIRM_CHANNELS + 2)
    ]
    read = KnowledgeSourceChannel(id="C0000READ", name="eng-api", follow="reading")
    notice = "Loom now reads the public messages of this channel."
    entry = _plain(kind="slack", name="notes", channels=[read, *waiting], notice=notice)
    answer_every_call(monkeypatch, 200, entry)
    assert run_source(INSPECT) == 0
    err = capsys.readouterr().err.strip().split("\n")
    assert err[0] == f"#eng-0 (C00000000) waits for its notice since {since}"
    assert err[CONFIRM_CHANNELS] == "and 2 more" and err[-1] == SETTLE_UNREAD
    said, _, command = err[-2].partition("Post the notice in each, then run: ")
    assert said == ""
    again = _command(shlex.split(command)[1:])
    assert again.confirm_channel == [f"C{n:08d}" for n in range(CONFIRM_CHANNELS)]
    assert (again.notice_sha256, again.members_notified) == (sha256_text(notice), True)
    # Without a notice, no command; nothing waits, no line.
    answer_every_call(monkeypatch, 200, _plain(kind="slack", name="notes", channels=waiting[:1]))
    assert run_source(INSPECT) == 0
    err = capsys.readouterr().err.strip().split("\n")
    assert err[-2] == "Loom could not build the notice. Check again."
    answer_every_call(monkeypatch, 200, _plain(kind="slack", name="notes", channels=[read]))
    assert run_source(INSPECT) == 0
    assert "waits for its notice" not in capsys.readouterr().err


def test_a_slack_source_names_its_offers_with_the_waiting_ones_and_the_app_step_left(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import shlex

    from server.cli.knowledge_source_inspect import SETTLE_UNOFFERED, SETTLE_UNREAD
    from server.knowledge.api.models_sources import KnowledgeSourceChannel
    from tests.unit.test_cli_knowledge_source import _command

    since = "2026-12-14T09:00:00+00:00"
    hint = "add the app to the channel: /invite @loom"
    channels = [
        KnowledgeSourceChannel(
            id="C0000ENG1", name="eng-api", follow="pending_notice", pending_since=since
        ),
        KnowledgeSourceChannel(
            id="C0000ENG2",
            name="eng-web",
            follow="proposed",
            origin="propose",
            proposed_since=since,
        ),
        KnowledgeSourceChannel(
            id="C0000ENG3",
            name="eng-ops",
            follow="awaiting_member",
            origin="propose",
            confirmed_at=since,
            hint=hint,
        ),
    ]
    notice = "Loom now reads the public messages of this channel."
    answer_every_call(
        monkeypatch, 200, _plain(kind="slack", name="notes", channels=channels, notice=notice)
    )
    assert run_source(INSPECT) == 0
    err = capsys.readouterr().err.strip().split("\n")
    at = err.index(f"#eng-api (C0000ENG1) waits for its notice since {since}")
    assert err[at + 1] == f"#eng-web (C0000ENG2) proposed since {since}"
    said, _, command = err[at + 2].partition("Post the notice in each, then run: ")
    assert said == "" and _command(shlex.split(command)[1:]).confirm_channel == [
        "C0000ENG1",
        "C0000ENG2",
    ]
    assert err[at + 3 : at + 6] == [
        SETTLE_UNREAD,
        SETTLE_UNOFFERED,
        f"#eng-ops (C0000ENG3) confirmed; {hint}",
    ]
    # Offers alone, one back to its notice among them: no line about removing the app,
    # which is not in an offered channel.
    rewaiting = channels[1].model_copy(
        update={"id": "C0000ENG4", "follow": "pending_notice", "pending_since": since}
    )
    offers = [channels[1], rewaiting]
    answer_every_call(monkeypatch, 200, _plain(kind="slack", name="notes", channels=offers))
    assert run_source(INSPECT) == 0
    err = capsys.readouterr().err
    assert f"#eng-web (C0000ENG4) waits for its notice since {since}" in err
    assert SETTLE_UNOFFERED in err and SETTLE_UNREAD not in err


def test_a_slack_source_counts_its_channels_waiting_for_the_mining_notice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a read channel waiting for the notice that names mining is not counted
    in the mining block, or counted twice, named, or confirmed by the printed command, or
    is said to be settled by removing the app."""
    import shlex

    from server.cli.knowledge_source_inspect import SETTLE_UNMINED, SETTLE_UNREAD
    from server.core.hashing import sha256_text
    from server.knowledge.api.models_sources import (
        KnowledgeSourceChannel,
        KnowledgeSourceMiningNotice,
        KnowledgeSourceMiningView,
    )
    from tests.unit.test_cli_knowledge_source import _command

    since = "2026-12-14T09:00:00+00:00"
    unmined = [
        KnowledgeSourceChannel(
            id=f"C0000MIN{n}", name=f"eng-{n}", status="mining_pending_notice", pending_since=since
        )
        for n in (1, 2)
    ]
    read = KnowledgeSourceChannel(id="C0000READ", name="eng-api", read_from=since)
    notice = "Loom now reads the public messages of this channel, and a model reads them."
    waiting = KnowledgeSourceMiningNotice(
        count=2, channels=[c.id for c in unmined], notice_sha256=sha256_text(notice)
    )
    mining = KnowledgeSourceMiningView(mine_decisions=True, pending_notice=waiting)
    entry = _plain(
        kind="slack", name="notes", channels=[read, *unmined], notice=notice, mining=mining
    )
    answer_every_call(monkeypatch, 200, entry)
    assert run_source(INSPECT) == 0
    printed = capsys.readouterr()
    counted = "Waiting for the mining notice: 2 channels"
    assert printed.out.splitlines().count(counted) == 1
    err = printed.err.strip().split("\n")
    assert err[:2] == [
        f"#eng-1 (C0000MIN1) waits for the mining notice since {since}",
        f"#eng-2 (C0000MIN2) waits for the mining notice since {since}",
    ]
    said, _, command = err[2].partition("Post the notice in each, then run: ")
    again = _command(shlex.split(command)[1:])
    assert said == "" and again.confirm_channel == ["C0000MIN1", "C0000MIN2"]
    assert again.notice_sha256 == sha256_text(notice)
    assert err[3:] == [SETTLE_UNMINED] and SETTLE_UNREAD not in err


def test_a_recording_source_without_the_participants_scope_says_which_it_lacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scope = "meeting:read:list_past_participants:admin"
    probe = KnowledgeSourceCheckOutput(
        name="decks", documents=3, participants="unavailable", missing_scope=scope
    ).model_dump(mode="json")
    answer_every_call(monkeypatch, 200, probe)
    assert run_source(CHECK) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "participants: unavailable" in lines and f"missing_scope: {scope}" in lines
    shown = _shown(
        monkeypatch,
        capsys,
        _plain(kind="recording", participants="unavailable", missing_scope=scope),
    )
    assert "participants: unavailable" in shown and f"missing_scope: {scope}" in shown
    # A recording source says its links are off; every other kind answers false and
    # prints no line.
    assert "recording_links: no" in shown
    drive = _shown(monkeypatch, capsys, _plain(kind="gdrive", recording_links=False))
    assert not any(line.startswith("recording_links") for line in drive)
    on = _shown(monkeypatch, capsys, _plain(kind="recording", recording_links=True))
    assert "recording_links: yes" in on


def test_a_recording_source_lists_each_option_scope_it_lacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scope = "cloud_recording:read:meeting_transcript:admin"
    missing = [{"feature": "meeting_transcripts", "scope": scope}]
    probe = KnowledgeSourceCheckOutput(
        name="decks", documents=3, participants="available", missing_scopes=missing
    ).model_dump(mode="json")
    answer_every_call(monkeypatch, 200, probe)
    assert run_source(CHECK) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "missing_scopes: 1" in lines and f"  meeting_transcripts\t{scope}" in lines
    shown = _shown(monkeypatch, capsys, _plain(kind="recording", missing_scopes=missing))
    assert "missing_scopes: 1" in shown and f"  meeting_transcripts\t{scope}" in shown
    # --json prints the answer as it came.
    answer_every_call(monkeypatch, 200, probe)
    assert run_source([*CHECK, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["missing_scopes"] == missing
    # None lacking prints no section.
    plain = _shown(monkeypatch, capsys, _plain(kind="recording"))
    assert not any(line.startswith("missing_scopes") for line in plain)


def test_a_meeting_source_prints_its_turn_times_and_each_document_s(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the counts by time precision print as one JSON object or print a line
    for 0, sit after the mined decisions, or when a document's row drops its precision and
    item time."""
    document = KnowledgeSourceDocument(
        source_uri="zoom:85746065432/abc",
        title="Planner sync",
        ingested_at="2026-02-01T00:00:00+00:00",
        time_precision="turn",
        item_time="2026-01-30T15:00:00+00:00",
    )
    answer = _plain(
        kind="recording",
        documents=[document],
        time_precision_counts={"turn": 1012, "marker": 0, "section": 6, "pending": 12},
        cascade={"retired": 3, "deleted": 0, "kept": 0},
    )
    lines = _shown(monkeypatch, capsys, answer)
    at = lines.index("time_precision_counts:")
    assert lines[at : at + 6] == [
        "time_precision_counts:",
        "  turn: 1012",
        "  section: 6",
        "  pending: 12",
        "cascade:",
        "  retired: 3",
    ]
    assert lines[lines.index("documents: 1") + 1] == (
        "  zoom:85746065432/abc\tPlanner sync\t2026-02-01T00:00:00+00:00\tturn"
        "\t2026-01-30T15:00:00+00:00"
    )
    # A source with no meeting or chat answers {} and prints no block.
    assert "time_precision_counts:" not in _shown(monkeypatch, capsys, _plain())


def test_a_slack_source_prints_its_opt_out_reaction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shown = _shown(monkeypatch, capsys, _plain(kind="slack", optout_reaction="no_entry_sign"))
    assert "optout_reaction: no_entry_sign" in shown
    unset = _shown(monkeypatch, capsys, _plain(kind="slack"))
    assert not any(line.startswith("optout_reaction") for line in unset)


def test_an_issue_source_prints_its_history_fields_on_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when inspect leaves out the fields a source shows as History turns, prints no
    word for a source that reads no history, or prints the line for an answer without
    the list."""

    def history(options: dict[str, Any] | None) -> list[str]:
        shown = _shown(monkeypatch, capsys, _plain(kind="github", kind_options=options))
        return [line for line in shown if line.startswith("History fields")]

    assert history({"issue_event_fields": ["status", "assignee"]}) == [
        "History fields: status, assignee"
    ]
    assert history({"issue_event_fields": []}) == ["History fields: none"]
    assert history({"private_repositories_attested": True}) == []
    assert history(None) == []


def test_a_repository_stuck_at_a_page_prints_stuck_since_when_and_the_command_to_sync(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.cli.knowledge_source_inspect import STUCK_STEP
    from server.knowledge.api.models_sources import KnowledgeSourceRepositoryState

    since = "2026-12-14T09:00:00+00:00"
    stuck = KnowledgeSourceRepositoryState(
        repository="acme/api",
        status="no_access",
        reason="http_502",
        stuck_since=since,
        stuck_size=1,
        stamp="2026-12-14T08:00:00.000Z",
        documents=694,
    )
    refused = KnowledgeSourceRepositoryState(
        repository="acme/web", status="no_access", reason="http_403", documents=3
    )
    sync = KnowledgeSourceSync(status="failed", repositories=[stuck, refused])
    entry = _plain(kind="github", name="issues", sync=sync)
    argv = ["inspect", "--namespace", "team-a", "--org", "acme", "--name", "issues"]
    answer_every_call(monkeypatch, 200, entry)
    assert run_source(argv) == 0
    out, err = capsys.readouterr()
    lines = out.split("\n")
    at = lines.index("repositories: 2")
    # The wire's no_access is worded `stuck` for the stuck one alone.
    assert lines[at + 1 : at + 3] == [
        "  acme/api\tstuck\thttp_502\t\t\t2026-12-14T08:00:00.000Z\t694",
        "  acme/web\tno_access\thttp_403\t\t\t\t3",
    ]
    # The run's own server and org, then the namespace and the source.
    command = (
        "loom knowledge source sync-now --server-url http://x --org acme "
        "--namespace team-a --name issues"
    )
    assert err.strip().split("\n") == [
        f"acme/api stuck since {since}: its next page fails at size 1",
        STUCK_STEP.format(command=command),
    ]
    # The JSON form names it on standard error too.
    answer_every_call(monkeypatch, 200, entry)
    assert run_source([*argv, "--json"]) == 0
    assert command in capsys.readouterr().err
    # A repository that is not stuck prints neither line.
    answer_every_call(
        monkeypatch,
        200,
        _plain(kind="github", name="issues", sync={"repositories": [refused.model_dump()]}),
    )
    assert run_source(argv) == 0
    out, err = capsys.readouterr()
    assert "stuck" not in out and "stuck" not in err


def test_a_repository_s_pull_requests_print_their_status_count_and_listing_stamp(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the text form leaves out a repository's pull request cells, so an
    operator never reads that the App lacks the pull request permission."""
    from server.knowledge.api.models_sources import KnowledgeSourceRepositoryState

    refused = KnowledgeSourceRepositoryState(
        repository="acme/api", status="ok", documents=12, pulls_status="missing_permission"
    )
    listing = KnowledgeSourceRepositoryState(
        repository="acme/web",
        status="ok",
        documents=3,
        pulls_status="backfilling",
        pull_documents=4,
        backfill_stamp="2026-11-02T10:00:00Z",
    )
    sync = KnowledgeSourceSync(status="ok", repositories=[refused, listing])
    answer_every_call(monkeypatch, 200, _plain(kind="github", name="issues", sync=sync))
    argv = ["inspect", "--namespace", "team-a", "--org", "acme", "--name", "issues"]
    assert run_source(argv) == 0
    lines = capsys.readouterr().out.split("\n")
    at = lines.index("repositories: 2")
    assert lines[at + 1 : at + 3] == [
        "  acme/api\tok\t\t\t\t\t12\tmissing_permission",
        "  acme/web\tok\t\t\t\t\t3\tbackfilling\t4\t2026-11-02T10:00:00Z",
    ]


def test_a_mail_sources_mailboxes_print_with_their_lines() -> None:
    """Fails when inspect leaves out a mail source's mailboxes, or prints a mailbox's
    refusal or evidence in place of the card's lines."""
    out = {
        "name": "help",
        "mailboxes": [
            {
                "address": "help@example.com",
                "verdict": "ok",
                "text": "Reading: attested (support queue)",
                "scope_text": "Credential scope unverified",
                "evidence": {"type": "", "credential_scope": "unscoped"},
            },
            {
                "address": "news@example.com",
                "verdict": "pending",
                "text": "Waiting for the worker's evidence",
                "scope_text": "",
            },
        ],
    }
    lines = inspect_cli._text(out, (), inspect_cli.INSPECT_SECTIONS, ())
    assert lines[-3:] == [
        "mailboxes: 2",
        "  help@example.com\tReading: attested (support queue)\tCredential scope unverified",
        "  news@example.com\tWaiting for the worker's evidence",
    ]


def test_inspect_prints_a_mail_sources_terms_line_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `inspect` words a mail source's terms itself, or leaves out the line the
    entry answered or the sender exclusions it stores, which an update replaces whole."""
    line = (
        "Copies kept 7 days under the provider's terms; mined decisions purge with them. "
        "Outside senders' bodies are not stored under the provider's terms"
    )
    answer = _assigned(mail_terms_line=line, sender_exclusions=["@example.org", "ben@example.com"])
    shown = _shown(monkeypatch, capsys, answer)
    assert f"mail_terms_line: {line}" in shown
    assert "sender_exclusions: @example.org, ben@example.com" in shown
