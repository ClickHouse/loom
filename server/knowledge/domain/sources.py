"""Document sources a namespace's admins, or its writers from their own connected
accounts, register (`knowledge.source.*`): the kinds, the name rule, each kind's items
and the configuration form a build without items reads. Pure: no I/O.

A source's items and configuration hold ids and filters only, never a host or a
URL: each kind's API host is a constant of its client module, so no
caller-supplied host is ever connected to.

A `gdrive`, `notion` or `linear` source reads a list of items (`parse_items`);
`config` in the id-list form (`folder_ids`, `page_ids`, `project_ids`) is turned into
items (`items_from_config`) and written alongside them while every item fits in
it (`config_from_items`). A `recording` source keeps its config and has no items. A
`slack` source reads channel items, each stamped with the time reading started
(`read_from`), at most one follow item, whose patterns name the joined channels it
reads once each one's notice is confirmed, and at most one propose item, whose patterns
name the public channels it offers an admin to confirm; it keeps `backfill_days` and the
workspace's `team_id` in its config. A `linear` source reads either project items, or
team items and at most one workspace item, each with the data sets it reads (`include`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple

from pydantic import BaseModel

from server.core import github_values
from server.core.errors import BadConfigError, NotFoundError, ValidationError
from server.core.listed_names import quoted_name
from server.core.principals import READS_AS_LABEL, READS_AS_LABEL_RULE, READS_AS_MAX_LABELS
from server.knowledge.domain import (
    audience_admission,
    failures,
    recording_scope,
    revalidation,
    source_containers,
    source_probe_state,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.audience_admission import AUDIENCE_ADMISSION, Enrolment
from server.knowledge.domain.native_proof import NATIVE_PERSON_LISTING, NATIVE_PROVEN
from server.knowledge.domain.refusal_text import shown, unknown_keys
from server.live.domain.cards import CARD_ROOT as LIVE_CARD_ROOT
from server.settings import settings
from server.tracker.domain.sources import SOURCE_NAME_RE

# The kinds a source may be. Each has a config parser here and a probe in
# `server.knowledge.app.source_probes`.
KINDS = ("gdrive", "github", "linear", "notion", "recording", "slack")
# The kind a worker source's row and listings carry (`wire_kind`).
WORKER_KIND = "mcp"
# Every kind a source row carries and a search's `kinds` selects sources by: a key kind
# may take none of them.
ROW_KINDS: frozenset[str] = frozenset((*KINDS, WORKER_KIND))
# The kind whose items are chat channels, each a container of its own copies.
CHAT_KIND = "slack"

# The shared-folder store's type of a folder: a folder, never a file the sync reads.
_FOLDER_MIME = "application/vnd.google-apps.folder"
# A shared-folder store's file kinds, by the name a config's `include` uses, in the
# order a stored `include` keeps them (`parse_include`): a kind is only ever appended.
GDRIVE_MIME_TYPES = {
    "docs": "application/vnd.google-apps.document",
    "slides": "application/vnd.google-apps.presentation",
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "sheets": "application/vnd.google-apps.spreadsheet",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    # An upload the store types otherwise (`text/x-markdown`, a generic binary) is not
    # listed as Markdown.
    "md": "text/markdown",
    "txt": "text/plain",
    "csv": "text/csv",
    "html": "text/html",
}
# Audio and video by media-type prefix, since the store names many types for each: a file
# of a media kind is transcribed (a source media job), never fetched as a document. Listed
# after GDRIVE_MIME_TYPES in a stored `include`.
GDRIVE_MEDIA_KINDS = {"audio": "audio/", "video": "video/"}
# Every name a config's `include` or a filter's `kinds` takes, in the order they are stored.
_INCLUDE_KINDS = (*GDRIVE_MIME_TYPES, *GDRIVE_MEDIA_KINDS)
# The kinds a config without `include` takes. `docx` is read when a config names it and
# is left out of the default, so a build that does not know it still syncs every source
# a default config made (docs/architecture/rolling-upgrades.md).
GDRIVE_DEFAULT_INCLUDE = ("docs", "slides", "pdf", "pptx")
# The file kinds GDRIVE_FORMATS_MIGRATION teaches: an older build's listing fails on a
# kind it does not know, so a source names one in `include` or in a filter's `kinds`
# only once every live process reads it.
GDRIVE_FORMATS = frozenset({"sheets", "xlsx", "md", "txt", "csv", "html"})
# A folder id goes into the store's query string, so only its own alphabet passes.
_FOLDER_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,128}")
MAX_FOLDERS = 20  # not a setting: the add op's wire contract (1 to 20 folders)
# A tracker's id, a project's, a team's or a user's, is a UUID, lower-cased as its API
# answers it; a project's or a team's travels as a GraphQL variable.
TRACKER_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MAX_PROJECTS = 20  # not a setting: the add op's wire contract (1 to 20 projects)
MAX_TEAMS = 100  # not a setting: the add and update ops' wire contract
MAX_WORKSPACES = 1  # not a setting: the add and update ops' wire contract
# A tracker source's items of each type, at most: projects, or teams and the workspace.
LINEAR_ITEM_BOUNDS = {"project": MAX_PROJECTS, "team": MAX_TEAMS, "workspace": MAX_WORKSPACES}
# A tracker team's key, as its issues' identifiers carry it (ENG in ENG-12), upper-cased.
_TEAM_KEY_RE = re.compile(r"[A-Z0-9_-]{1,16}")
# The data sets a tracker team or workspace item reads, in the order an answer lists them,
# and those it reads when it names none: customer requests only when named.
LINEAR_DATA_SETS = ("issues", "projects", "project_updates", "documents", "customer_requests")
LINEAR_DEFAULT_INCLUDE = LINEAR_DATA_SETS[:-1]
# A page store's page and database ids, together, at most.
MAX_PAGE_STORE_IDS = 20  # not a setting: the add op's wire contract, few enough to probe each
# A page store source's exclusion items (`exclude_data_source`, `exclude_creator`), at most.
MAX_NOTION_EXCLUSIONS = 100  # not a setting: the add and update ops' wire contract
# A page store's item types that keep pages out of a workspace item's reading.
NOTION_EXCLUSIONS = ("exclude_data_source", "exclude_creator")

# The title a recording turn gives a transcript from its listing (source_sync_recording),
# which names the meeting: "Meeting <id> <YYYY-MM-DD HH:MM> UTC".
LISTING_TITLE_RE = re.compile(
    r"^Meeting ([0-9]{9,12}) [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC$"
)

# A Slack source's channels: public ones only, by id (C…); an old private (G…) or a
# direct (D…) conversation is never read.
SLACK_CHANNEL_ID_RE = re.compile(r"C[A-Z0-9]{6,20}")
# A channel of a source that reads private channels (`private_slack`): a private channel
# made before Slack gave them C ids has a G id. A direct conversation (D…) never matches.
PRIVATE_CHANNEL_ID_RE = re.compile(r"[CG][A-Z0-9]{6,20}")
MAX_SLACK_CHANNELS = 50  # not a setting: the add and update ops' wire contract
DEFAULT_BACKFILL_DAYS = 30  # not a setting: the wire default of backfill_days
MAX_BACKFILL_DAYS = 3_650  # not a setting: the wire bound of backfill_days
# not a setting: the highest window a build without SLACK_BACKFILL_MIGRATION reads
BACKFILL_GATED_ABOVE = 365
# The migration whose build first knows the `slack` kind: a `slack` source is added or
# changed only once every live process runs it, since an older build's sync would run
# its folder turn on the row.
SLACK_SOURCE_MIGRATION = 237
# The migration whose build first reads a document bound above DOCUMENTS_BEFORE_GATE, in
# `knowledge_source_max_documents` or in an assignment. Until every live process runs
# it, `settings.set` refuses such a bound (`server.insights.app.setting_gates`), and a
# repository's documents read it as the older build does
# (`server.code.app.index.repo_documents`).
MAX_DOCUMENTS_MIGRATION = 281  # not a setting: the number of the gate migration
# The largest document bound a build before MAX_DOCUMENTS_MIGRATION reads, in its setting
# and in an assignment it decodes.
DOCUMENTS_BEFORE_GATE = 200_000  # not a setting: the bound of the previous release
# The migration whose build first knows the removal cause `credential_revoked`: a Slack
# source whose token stays revoked has its copies removed with it only once every live
# process runs it, since an older build's `knowledge.restore` cannot answer the cause.
REVOKED_PURGE_MIGRATION = 282
# The migration whose build first keeps `kind_options` in a source's options: they are
# stored only once every live process runs it, since an older build rewrites the options
# from the fields it knows and would drop them.
KIND_OPTIONS_MIGRATION = 287
# The migration whose build first reads the file kinds of GDRIVE_FORMATS and a Drive
# source's `include_comments`: a source names either only once every live process runs
# it, since an older build's listing fails on the kinds and its writes leave the
# comments out.
GDRIVE_FORMATS_MIGRATION = 291
# The migration whose build first reads a Slack `backfill_days` above BACKFILL_GATED_ABOVE.
SLACK_BACKFILL_MIGRATION = 294
# The migration whose build first reads a Slack source's `follow` item and its
# `confirm_channels`: an older build's sync reads every item as a channel.
SLACK_FOLLOW_MIGRATION = 299
# The migration whose build first reads a source assigned to a worker with
# `MIRRORED_ACCESS`, the claim answer's `access_lists` and a `checked_at` in a stored
# access list: each is written only once every live process runs it.
ACCESS_LISTS_MIGRATION = 306
# The migration whose build first reads a source assigned to a worker whose `access` was
# switched: it withholds the copies a switch to MIRRORED_ACCESS left in the namespace,
# retires the entries a switch queues and starts no turn while either home holds one. A
# source is switched only once every live process runs it.
ACCESS_SWITCH_MIGRATION = 311
# The migration whose build first reads a Slack source of private channels: its
# `private_channels` and `audience_attested` options and a `slack` row with
# MIRRORED_ACCESS. An older build would rewrite such a row without its options, and its
# sync would check the token against the public scope set.
SLACK_PRIVATE_MIGRATION = 320
# The migration whose build first keeps a Drive source's copies under a rolling window
# (`server.knowledge.domain.rolling`): a source takes `rolling_days` and
# `rolling_rederive`, and a turn starts the window's clock, derives copies again and
# purges the versions below them, only once every live process runs it, since an older
# build reads neither option and cannot answer the removal cause `rolling_expired`.
GDRIVE_ROLLING_MIGRATION = 328
# The migration whose build first takes a worker commit's error code `upstream_disabled`:
# a claim lists the word only once every live process runs it, since an older build
# refuses the commit, and the turn's ending is lost until its claim lapses.
UPSTREAM_DISABLED_MIGRATION = 343
# The migration whose build first knows the `github` kind: its `repository` items, its
# App credential and its `private_repositories_attested` option. A `github` source is
# added or changed only once every live process runs it, since an older build would list
# the row with a kind it does not know and drop its items on an update.
GITHUB_SOURCE_MIGRATION = 345
# The migration whose build first reads a tracker source's `team` and `workspace` items
# and the data sets each one names (`include`). Such a source is added or changed only once
# every live process runs it: an older build's turn would read it as a list of projects and
# find none.
LINEAR_ISSUES_MIGRATION = 346
# The migration whose build first reads a tracker source credential that holds an app's
# client credentials (`server.clients.linear.client_credentials`). Such a credential is
# added or rotated in only once every live process runs it: an older build would send the
# JSON object to the tracker as an API key.
LINEAR_APP_CREDENTIAL_MIGRATION = 348
# The migration whose build first reads a tracker source's `archived`, `private_teams` and
# `private_teams_attested` options and syncs a shared tracker source with MIRRORED_ACCESS
# into its namespace's mirror. Such a source is added or changed only once every live
# process runs it: an older build would rewrite the row without its options, and would not
# sync a mirrored tracker source at all.
LINEAR_LIFECYCLE_MIGRATION = 387
# The migration whose build first reads a Slack source's `propose` item and the entries of
# the channels it offers. An older build's sync drops the offers, takes the channels read
# from one as followed ones or retires their copies, and clears `follow_confirmed` on a
# source that holds a propose item but no follow item.
SLACK_NAME_RULES_MIGRATION = 352
# The migration whose build first keeps a source's recheck age (RECHECK_AFTER_S) in its
# options: a source stores one only once every live process runs it, since an older
# build rewrites a native row's options from the keys it knows and would drop it.
RECHECK_AGE_MIGRATION = 356
# The migration whose build first keeps a native source's pause (PAUSED) in its options and
# honours it: a source is paused only once every live process runs it, since an older
# build syncs a paused source and rewrites a native row's options from the keys it knows,
# which would drop the pause.
SOURCE_PAUSE_MIGRATION = 365
# The migration whose build first holds a Slack channel's documents back from mining until
# its members were told that a model reads them (`slack.mining_hold`). A source's mining
# is turned on only once every live process runs it: an older build's mining leg would
# mine every read channel at once, whatever its notice said.
SLACK_MINING_NOTICE_MIGRATION = 359
# The migration whose build first reads a page store source's `workspace` item and its
# exclusions (`NOTION_EXCLUSIONS`). Such a source is added or changed only once every live
# process runs it: an older build would read it as a source with no page or database, and
# a full turn of it would retire every copy the source holds.
NOTION_WORKSPACE_MIGRATION = 378
# The migration whose build first runs a page store source's id pass and reads its
# `unshare_bound_s` option. The option is set only once every live process runs it: an
# older build runs no pass, so it would never hold the bound the option sets.
NOTION_UNSHARE_MIGRATION = 384
# The migration whose build first reads a github repository item's `boards` and the
# kind's `board_rules` option. Either is written only once every live process runs it: an
# older build refuses the item field on an update and keeps no proposal or board link.
GITHUB_BOARDS_MIGRATION = 438
# The migration whose build first writes an issue's field changes as event turns
# (`discussion_turns.turn_kind`) and reads the `github` and `linear` kinds'
# `issue_event_fields` option. Before every live process runs it, a turn reads no history
# and the option is refused: an older build would write the event turns as messages.
ISSUE_EVENTS_MIGRATION = 479
# The migration whose build first reads a Drive source's `terms_attestation`, reads a
# source under a window as rolling to its revocation purge whatever its card computes, and
# finishes an entry of cause `source_removed`. The attestation, a removal's purge entry and
# a refused token's clock are written only once every live process runs it: an older
# build's card keeps the 30-day limit over an attested source, its purge leg ends a shared
# source's entry `not_rolling` and skips a removal's, and it shows a running clock as a
# chat source's deletion date.
TERMS_ATTESTATION_MIGRATION = 510
# The migration whose build first mines a rolling source and keeps none of its decisions
# under the provider's terms: the decision cascade keeps no confirmed, pinned or restored
# decision for `rolling_expired`, and the governance pass stamps each decision mined from
# a rolling copy before the copy's window ends. Mining is turned on for a rolling source
# only once every live process runs it, since an older build's cascade keeps a confirmed
# decision past the window.
ROLLING_MINING_MIGRATION = 515
# A follow item's patterns: a channel name's characters, `*` and `?`, and no class.
MAX_FOLLOW_GLOBS = 20  # not a setting: the add and update ops' wire contract
MAX_GLOB_CHARS = 100  # not a setting: the add and update ops' wire contract
MAX_CONFIRM_CHANNELS = 100  # not a setting: the update op's wire contract
_GLOB_RE = re.compile(rf"[a-z0-9_*?-]{{1,{MAX_GLOB_CHARS}}}")
# A GitHub repository item's ignore lists: labels and logins, each matched without case.
MAX_IGNORE_ENTRIES = 50  # not a setting: the add and update ops' wire contract
MAX_IGNORE_CHARS = 256  # not a setting: the add and update ops' wire contract
IGNORE_LISTS = ("ignore_labels", "ignore_issue_authors", "ignore_comment_authors")
# A repository item's board numbers: GitHub numbers an owner's boards from 1, in an Int.
MAX_BOARD_NUMBER = 2**31 - 1  # not a setting: the upstream's integer bound

# A source's items, at most.
MAX_ITEMS = 300  # not a setting: the add and update ops' wire contract
# Items a probe checks, at most: every item while there are this many, else the
# ones added last.
SAMPLE_ITEMS = 20  # not a setting: the add and update ops' wire contract
# A source's walk of its recursive folders: levels of subfolders, and subfolders in all,
# at most. The roots are walked together, so a turn spends a bounded number of queries
# however many recursive items the source holds.
MAX_DEPTH = 8  # not a setting: the items' wire contract
MAX_WALK_FOLDERS = 500  # not a setting: the items' wire contract
# Each kind's item types and the fields each takes besides `type`.
ITEM_FIELDS: dict[str, dict[str, frozenset[str]]] = {
    "gdrive": {
        "folder": frozenset({"id", "recursive"}),
        "file": frozenset({"id"}),
        "shared_drive": frozenset({"id"}),
        "filter": frozenset({"name_contains", "kinds", "modified_after", "in"}),
    },
    "github": {"repository": frozenset({"id", "owner", "name", "pulls", "boards", *IGNORE_LISTS})},
    "notion": {
        "page": frozenset({"id"}),
        "database": frozenset({"id"}),
        "workspace": frozenset(),
        # A data source's id, or a page-store link to it, stored as its dashed id.
        "exclude_data_source": frozenset({"id"}),
        # A person's or an integration's id (a dashed UUID).
        "exclude_creator": frozenset({"id"}),
    },
    "linear": {
        "project": frozenset({"id", "slug_id"}),
        "team": frozenset({"id", "key", "include"}),
        "workspace": frozenset({"include"}),
    },
    # `read_from` is accepted as list answers it and dropped: the server stamps it.
    "slack": {
        "channel": frozenset({"id", "read_from"}),
        "follow": frozenset({"include", "exclude"}),
        "propose": frozenset({"include", "exclude"}),
    },
}
# A filter's fields go into a store query (escaped by the client), so each has a
# narrow pattern: a name fragment of printable characters and an ISO date.
_NAME_FRAGMENT_RE = re.compile(r"[^\x00-\x1f\x7f]{1,100}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# A tracker project's short id, as its link carries it; the probe resolves it to the
# project's UUID.
_PROJECT_SLUG_ID_RE = re.compile(r"[0-9a-f]{12}")

# The actor the sync worker writes a source's documents as. Its kind is neither
# `human` nor `process`, the only kinds a token maps to, so no token writes as it.
# One request does: a worker subject's upload to its assigned source, where the
# server sets this actor after it proved the turn, never from a request field, and
# the row names the calling subject in its metadata (`source_worker_subject`). A
# source's documents are the live documents tagged `source:<name>` that this actor
# wrote; an assigned source's are those at its own addresses. Their `source:*` tags
# and `source_*` metadata belong to the worker: a write by anyone else that keeps the
# worker as the author (a re-save of the same text, a tag edit) may not change them
# (SOURCE_TAGS_LOCKED, SOURCE_METADATA_LOCKED), so what a row of this actor says of its
# source is what the sync recorded. A caller tags its own documents freely, and such a
# document is never a source's.
SYNC_WORKER_ACTOR = "worker:knowledge-source-sync"

# The actor the code ingest pass writes the documents of a repository's Markdown files
# as (`server.code.app.index.repo_documents`). No token writes as it either: a document
# under a repository's address prefix with another actor is some other writer's. The
# `source_*` metadata of its documents (the blob id, the link, the commit time) belongs
# to the pass as a synced document's belongs to the worker.
REPO_DOCUMENTS_ACTOR = "worker:code-repo-documents"

# The actor a live source's schema cards are written as (`server.live.app.cards`): one
# document per allowed table, at `live-card:<source>:<db.table>`, rebuilt from the
# table's comments and the live source's approved spec. No token writes as it, and no
# other writer may change or delete what is at that prefix (LIVE_CARD_LOCKED): a card's
# text changes only through what a namespace admin approves.
LIVE_CARDS_ACTOR = "worker:live-schema-cards"
# The review route of its writes and deletes: the text's owner, never refused.
LIVE_CARDS_REVIEW_ROUTE = "internal:live-schema-cards"


def require_live_card_writer(source_uri: str, writer: str) -> None:
    """Refuse a write, move, restore or delete at a live source's schema-card address by
    any writer but the cards writer: a card's text comes from the table's comments and
    the live source's approved spec, which only a namespace admin changes. A text write
    that leaves the card exactly as it is and sends no links and no change note, such as
    a rechunk's, does not call it (`writes._plan`). Erasure, retention and namespace
    deletion call no write route and are not refused."""
    if source_uri.startswith(LIVE_CARD_ROOT) and writer != LIVE_CARDS_ACTOR:
        raise ValidationError(
            f"{source_uri!r} is a live source's schema card; it is rebuilt from the table's "
            "comments and the live source's approved spec. Change those instead.",
            code="LIVE_CARD_LOCKED",
        )


# The actors whose documents keep the `source_*` metadata their writer recorded, each
# with what the refusal of a change calls it.
SOURCE_METADATA_OWNERS = {
    SYNC_WORKER_ACTOR: "a document source's sync",
    REPO_DOCUMENTS_ACTOR: "the code index, from a repository's Markdown file",
    LIVE_CARDS_ACTOR: "a live source's schema cards",
}
# The writers whose documents are a source's, a repository's Markdown files or a live
# source's schema cards: never a pushed set or an upload, though only a source's carry a
# `source:` tag.
SOURCE_ACTORS: Final = tuple(SOURCE_METADATA_OWNERS)

# The sync state of a source lives in loom.code_index_state under this key, and in
# Postgres mode in loom.cursors (`server/core/pg_cursors.py`) under this consumer.
STATE_KEY_PREFIX = "knowledge_source:"
SYNC_STATE_CONSUMER = "knowledge_source"
# The record of the copy of the ClickHouse sync rows into loom.cursors, which in Postgres
# mode every read, write and erasure of the state waits for
# (`server/knowledge/app/source_states_boot.py`).
SYNC_STATE_COPY = "knowledge_source_copy"
# The maps of a sync state keyed by document, which grow with the source: in Postgres mode
# each entry is a row of loom.cursor_entries, so a write changes only the entries that
# changed. The other fields stay in the head's `detail`.
DOCUMENT_MAPS = frozenset(
    {
        "mined",
        "extract_waits",
        "file_waits",
        "pictures_checked",
        "child_pages",
        "data_sources",
        "unshare_seen",
        "worker_copies",
        "rolling_purge_below",
        "rolling_expired",
        "rolling_mined",
        "rolling_terms_spent",
        "summaries_judged",  # a recording source's (`recording_summaries.JUDGED_KEY`)
        "slack_bot_threads_left_out",  # a chat source's (`source_sync_slack.BOT_THREADS_SEEN`)
    }
)
# The sync state's end of a source's first full listing that completed, set once: a source
# without it is still backfilling (mode advice demotes none such).
FIRST_FULL_KEY = "first_full_at"
# The sync state's list of the items a source's turns could not read, by name, which
# `ops.incidents` names beside the failing source: a GitHub source's repositories.
NO_ACCESS_KEY = "no_access"


# The entity kind a source's identity stream records its users as, unless it names
# another.
DEFAULT_IDENTITY_KIND = "person"

# `KnowledgeSource.access`: who a source's documents are shown to.
NAMESPACE_ACCESS = "namespace"  # every reader of the namespace
MIRRORED_ACCESS = "mirrored"  # a reader the store admits, from the namespace's mirror
# A presenter whose own complete listing held the item, from the namespace's mirror
# (`server.knowledge.domain.observed`).
OBSERVED_ACCESS = "observed"
# The `access` values whose copies live in the namespace's mirror.
MIRROR_ACCESS = frozenset({MIRRORED_ACCESS, OBSERVED_ACCESS})


def mirror_capable(kind: str) -> bool:
    """Whether a source of the native `kind` holding its own credential may be added with
    MIRRORED_ACCESS: the release's conformance run proves the kind keeps each item's
    permission list (`document_permissions`)."""
    return "document_permissions" in NATIVE_PROVEN.get(kind, frozenset())


@dataclass(frozen=True)
class WorkerSourceHistory:
    """Raw columns of a worker row: only `mcp_worker_source.decode_worker_source`
    decodes them, and retirement rewrites them as `store.sources._raw_columns` states."""

    legacy_kind: str
    source_kind: str
    config_json: str
    items_json: str
    options_json: str


# Where a group entry of a source's access lists finds its members: the source's own
# identity stream or crawl (`source`), or the org identity source (`org`). With `org` a
# group entry is matched by the directory's stable group id, and by one of the group's
# addresses only where `authoritative_directory` says the directory's addresses are the
# upstream's. A group the directory knows only by its display name admits nobody.
EvidenceMode = Literal["source", "org"]
EVIDENCE_SOURCE: EvidenceMode = "source"
EVIDENCE_ORG: EvidenceMode = "org"
EVIDENCE_MODES: tuple[EvidenceMode, ...] = (EVIDENCE_SOURCE, EVIDENCE_ORG)


@dataclass(frozen=True)
class GroupEvidence:
    mode: EvidenceMode = EVIDENCE_SOURCE
    authoritative_directory: bool = False

    @property
    def org(self) -> bool:
        return self.mode == EVIDENCE_ORG

    def stored(self) -> dict[str, Any] | None:
        """The value stored under GROUP_EVIDENCE, None for the default (nothing stored)."""
        if not self.org:
            return None
        return {"mode": self.mode, "authoritative_directory": self.authoritative_directory}


@dataclass(frozen=True)
class KnowledgeSource:
    """One registry row of `loom.knowledge_sources`; the credential stays sealed."""

    org: str
    namespace: str
    name: str
    kind: str
    # One registration's id: written once by add, carried by every later write.
    source_id: str
    # The options the source reads (`options_in`): a gdrive source's `include`, a
    # recording source's provider and ids. A worker row's registration stays in
    # `worker_history`. The store writes `stored_config(src)`.
    config: dict[str, Any] = field(default_factory=dict)
    # The things the source reads (`parse_items`); a row an older build wrote has them
    # filled from `config_json` by the store. A slack source's channels each carry the
    # `read_from` the server stamped when reading started.
    items: list[dict[str, Any]] = field(default_factory=list)
    # The sealed credential: in `credential_enc` while the source fits the id-list config
    # (a build without items can use it), else in `secret_enc`.
    credential_enc: str = ""
    secret_enc: str = ""
    # Who the documents are shown to: NAMESPACE_ACCESS, MIRRORED_ACCESS or OBSERVED_ACCESS;
    # a later build may write another value, which `served` refuses.
    access: str = NAMESPACE_ACCESS
    credential_mode: str = "shared"
    # Connected authority is explicit; created_by remains audit attribution only.
    owner_subject: str = ""
    connection_id: str = ""
    # Crawl authority is independent of connected ownership and audit attribution.
    crawl_options: dict[str, Any] = field(default_factory=dict)
    registrant_subject: str = ""
    approval_enc: str = ""
    crawl_generation: str = ""
    crawl_customer_id: str = ""
    crawl_credential_hash: str = ""
    # The worker subject an administrator assigned the source to (`is_assigned`); '' on
    # every other row, and on one a build without the column rewrote.
    worker_subject: str = ""
    # The mining switch of a source this build serves (`mining.switch_of`); stored only
    # when off, so a row without the key reads on. An assigned source's switch is its
    # controls' `mining_json`, never this field.
    mine_decisions: bool = True
    # When an admin turned mining on for the source while it was rolling (ISO UTC), the
    # one act that mines a rolling source; '' none, and once mining is turned off. Stored
    # under MINING_ENABLED_AT in a native row's options only when set.
    mining_enabled_at: str = ""
    # The repository id its documents are tagged `repo:<id>` with, so their names written
    # as code anchor there; '' none. Stored only when set.
    repo: str = ""
    # The options of its native kind (`server.knowledge.domain.kinds`), each as given; an
    # absent key takes the kind's default. A key this build does not know (a later
    # build's) is kept as stored. Stored only when set.
    kind_options: dict[str, Any] = field(default_factory=dict)
    # A namespace administrator's declared upstream rate (`rate_budget.stored`), {} for
    # none; stored only when set. A source assigned to a worker keeps its own in its sync
    # detail instead.
    rate_budget: dict[str, Any] = field(default_factory=dict)
    # Whether search and listing show the source's org-wide and link-shared copies
    # (`access_list.UNDISCOVERABLE_CLASSES`) to every reader their list admits, set by a
    # namespace administrator; stored under DISCOVER_ORG_WIDE in the row's options only
    # when on, by every kind and mode.
    discover_org_wide: bool = False
    # A namespace administrator's mapping, on a mirrored source, of bot identity labels to
    # principals its lists name (`parse_reads_as`): a bot reading on its own token reads a
    # copy whose list names a principal mapped to one of its labels. Stored under READS_AS
    # in the row's options only when it maps a label, a worker row's in its history bytes.
    reads_as: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Whether the row's stored mapping does not read, so `reads_as` maps nothing; never
    # stored. A mapping written over it replaces it, `{}` included.
    reads_as_unread: bool = False
    # Seconds after its source's listing past which one of the source's mirror copies
    # is rechecked live before it is served (`takes_recheck`), set by a namespace
    # administrator; 0 is off. Stored under RECHECK_AFTER_S in a native row's options
    # only when set.
    recheck_after_s: int = 0
    # Whether a namespace administrator paused the source's sync (`paused_option`): Loom
    # starts no turn, probe, backfill, live read or source media job run of it (the job
    # waits). A turn already running, a pass that read the registry before the pause, an act
    # that names the source (an item update's or rotation's probe, `check`,
    # `push_configure`) and a speaker erasure's preview, which looks up a person's chat
    # member ids with a Slack source's token, still call its upstream. Its copies follow
    # their clocks meanwhile: a mirrored source's are withheld once its last listing is
    # older than `knowledge_source_acl_stale_seconds`, and a namespace source's follow its
    # card's `deletion_lag_action` once its last complete listing passes the deletion bound.
    # Stored under PAUSED in a native row's options only when on; a worker row keeps its own
    # pause in its registration or assignment, and reads False here.
    paused: bool = False
    # Whether the source's worker reads its upstream's users and groups in identity turns,
    # and the entity kind its users are recorded as; set by a namespace administrator on a
    # source assigned to a worker, stored in the row's options only when not the default.
    identity_stream: bool = False
    identity_kind: str = DEFAULT_IDENTITY_KIND
    # Whether an org admin designated this assigned source as its org's identity source
    # (`org_identity`), whose identity turns write the org's people, directory aliases and
    # flattened memberships; stored in the row's options only when on. An inactive row
    # keeps it until the retirement worker has retired the source's evidence.
    org_identity: bool = False
    # Where a group entry of the source's access lists finds its members
    # (`GroupEvidence`); stored in the row's options only when not the default.
    group_evidence: GroupEvidence = field(default_factory=GroupEvidence)
    # The bots a collection admin enrolled on the source, each bound to the group audiences
    # it may read the source's per-item copies under (`audience_admission.Enrolment`); ()
    # for none. Stored under AUDIENCE_ADMISSION in the row's options, a worker row's in its
    # history bytes, only when set.
    audience_admission: tuple[Enrolment, ...] = ()
    # Whether the row's stored audience admission does not read, so it enrols no bot;
    # never stored. A value written over it replaces it, `[]` included.
    audience_admission_unread: bool = False
    # `<kind>:<tenant id>`: the upstream tenant its own credential reads, as the kind
    # reports it (`source_covering.shared_tenant`), '' while unknown; stored under
    # TENANT_KEY in a native row's options only when known. A connected source keeps its
    # tenant in its sync state instead (`source_covering.connected_tenant`).
    tenant_key: str = ""
    # Why an administrator keeps the source beside another registration of its tenant, at
    # most DUPLICATE_REASON_CHARS; '' none. Stored under DUPLICATE_REASON in a native
    # row's options only when set.
    duplicate_reason: str = ""
    # A person's acknowledgement of what the source exposes to every reader of its
    # collection (`COLLECTION_WIDE_ACK`): {at, reader_count, preview_sha256, exposure},
    # when it was given, the reader count it was given for, the hash it confirmed and the
    # exposure summary the panel showed; {} for none. It names no person: the governance
    # journal's record of the write names who gave it. Stored in the row's options, a
    # worker row's in its history bytes, only when set.
    collection_wide_ack: dict[str, Any] = field(default_factory=dict)
    # A worker, push or table source's declaration of whether its upstream restricts items
    # per reader (`UPSTREAM_RIGHTS`): {value, at}, naming no person as the acknowledgement
    # names none; {} none. Stored as the acknowledgement is.
    upstream_rights: dict[str, Any] = field(default_factory=dict)
    # The deadline, ISO time, from which a source due an acknowledgement or a declaration
    # it lacks is withheld (`exposure.ack_state`); '' while it has none yet. Stored as the
    # acknowledgement is.
    ack_due_at: str = ""
    created_by: str = ""
    active: bool = True
    # On an inactive row: an admin asked for the source's documents to be retired.
    pending_delete: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # The row's version as stored, which every rewrite raises; 0 on a row not yet read
    # back. A worker's turn ends when it changes.
    version: int = 0
    worker_history: WorkerSourceHistory | None = field(default=None, repr=False)
    # The namespace's mirror, which the sync sets before a mirrored source's turn; never
    # stored.
    mirror: str = ""
    # The source's environment tier ('' inherits the deployment's) and a namespace admin's
    # override for another tier than the deployment's (`environment_tier.override_json`,
    # '' none). A writer that encodes a held registration's row again carries both through
    # `same_registration`.
    tier: str = ""
    tier_override: str = ""


def source_not_found(namespace: str, name: str) -> NotFoundError:
    """The 404 every source op answers for a source `namespace` does not hold."""
    return NotFoundError(
        f"no document source {shown(name)} in {quoted_name(namespace)}", code="SOURCE_NOT_FOUND"
    )


def normalize_name(name: str) -> str:
    return name.strip().lower()


def valid_name(name: str) -> bool:
    return bool(SOURCE_NAME_RE.fullmatch(name))


def state_key(name: str) -> str:
    return STATE_KEY_PREFIX + name


def source_key(org: str, namespace: str, name: str) -> str:
    """A source's key in the sync's cursor, its states and its turn lease."""
    return f"{org}/{namespace}/{name}"


def turn_lease_name(org: str, namespace: str, name: str) -> str:
    """The lease a source's sync turn holds; build N-1 takes the same name."""
    return f"knowledge-source-sync:{source_key(org, namespace, name)}"


# The TTL of that lease, which outlives a stalled renewal by this much; it is renewed while
# held. A speaker erasure waits out a lapsed turn by it (`speaker_saga.turn_wait_max_s`).
TURN_LEASE_TTL_S = 120.0  # not a setting: the erasure's wait for sync turns is derived from it


# The prefixes of `source_tag` and `source_id_tag`, which a reader of a tag strips.
SOURCE_TAG_PREFIX = "source:"
SOURCE_ID_TAG_PREFIX = "source-id:"


def source_tag(name: str) -> str:
    """The tag every document a source wrote carries."""
    return SOURCE_TAG_PREFIX + name


def source_id_tag(source_id: str) -> str:
    """The tag that makes a mirrored document its source's: in a mirror, ownership goes
    by the source's id, so a later source of the same name owns none of an earlier
    one's documents."""
    return SOURCE_ID_TAG_PREFIX + source_id


def mirror_uri(address: str, source_id: str) -> str:
    """A mirrored document's `source_uri`: the file's address and its source's id, so
    each source that reaches a file keeps its own copy and list."""
    return address + mirror_uri_suffix(source_id)


def mirror_uri_suffix(source_id: str) -> str:
    """The end of every `source_uri` a mirrored source writes."""
    return f"#{source_id}"


# A source id (a UUID, lower-cased as the registry writes it) after the `#` of a copy.
_SOURCE_SUFFIX_RE = re.compile(r"#([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def mirror_source_id(address: str) -> str:
    """The source id `address` ends in (`mirror_uri_suffix`), as each copy a mirror stores
    does; '' for any other address."""
    found = _SOURCE_SUFFIX_RE.search(address.strip())
    return found.group(1) if found else ""


def same_address_copies(source_uris: Iterable[str], registrations: Iterable[str]) -> list[str]:
    """The copies (`mirror_uri`) the sources `registrations` keep of the items stored at
    `source_uris`, each a mirrored copy's `source_uri`, other than `source_uris`
    themselves: sorted, without repeats. The item address is the text before the last
    `#`, so an address that holds a `#` keeps it; a URI without one adds none."""
    own = set(source_uris)
    ids = set(registrations)
    addresses = {address for uri in own if (address := uri.rpartition("#")[0])}
    return sorted({mirror_uri(address, sid) for address in addresses for sid in ids} - own)


def copy_tag(src: KnowledgeSource) -> str:
    """The tag that marks the source's documents its own: `source-id:<id>` for a source
    whose copies live in the mirror (`MIRROR_ACCESS`), `source:<name>` for any other."""
    if src.access in MIRROR_ACCESS:
        return source_id_tag(src.source_id)
    return source_tag(src.name)


def home(src: KnowledgeSource) -> tuple[str, str]:
    """Where the source's documents live and the tag that marks them its own
    (`copy_tag`): the namespace, or for a mirrored or observed source its mirror.
    ValueError for an `access` this build does not know, or a mirrored or observed source
    whose mirror is not known."""
    if src.access == NAMESPACE_ACCESS:
        return src.namespace, copy_tag(src)
    if src.access not in MIRROR_ACCESS:
        raise ValueError("a source's access is not one this build knows")
    if not src.mirror:
        raise ValueError("a source whose copies live in the mirror names no mirror")
    return src.mirror, copy_tag(src)


def has_home(src: KnowledgeSource) -> bool:
    """Whether `home(src)` answers: a namespace source's always, a mirrored or observed
    source's once it names its namespace's mirror (`mirrors.homed`). Such a source in a
    namespace with no mirror holds no copy."""
    return src.access == NAMESPACE_ACCESS or (src.access in MIRROR_ACCESS and bool(src.mirror))


def stored_uri(src: KnowledgeSource, address: str) -> str:
    """`address` as a copy of `src` is stored: a mirrored or observed source's with its
    suffix (`mirror_uri`), whether or not the address was given with it; any other
    unchanged."""
    if src.access not in MIRROR_ACCESS:
        return address
    return mirror_uri(address.removesuffix(mirror_uri_suffix(src.source_id)), src.source_id)


BACKFILL_KEY_PREFIX = "discussion_turn_backfill:"


def backfill_state_at(src: KnowledgeSource) -> tuple[str, str]:
    """The namespace and `loom.code_index_state` key of the turn backfill's state for
    `src`: under its namespace by name, or for a source whose copies live in the mirror
    (`MIRROR_ACCESS`) under its mirror by id, as its sync state, since its cursor and
    failures name mirror addresses. ValueError as `home`."""
    namespace, _tag = home(src)
    who = src.source_id if src.access in MIRROR_ACCESS else src.name
    return namespace, BACKFILL_KEY_PREFIX + who


# The re-derivation's state of a source, which its turn lease holder writes, and the
# cancel or resume a namespace admin writes beside it (`item_derive_keys`).
DERIVE_KEY_PREFIX = "item_derive:"
DERIVE_CONTROL_PREFIX = "item_derive_control:"
# The key of the alias catch-up's row of a namespace, and of its org row (namespace '').
DERIVE_ALIASES_KEY = "item_derive_aliases"
# The key of the alias repair's row of the namespace a check cut short stopped in: the
# last address it reached there, under that namespace, so the namespace's erasure
# deletes it.
DERIVE_ALIAS_REPAIR_KEY = "item_derive_alias_repair"


def item_derive_keys(src: KnowledgeSource) -> tuple[str, str]:
    """The `loom.code_index_state` keys of the re-derivation's state and control rows for
    `src`, which live where its copies do (`home`): by name, or for a source whose
    copies live in the mirror (`MIRROR_ACCESS`), whose addresses are its mirror's, by id,
    as its turn backfill's."""
    who = src.source_id if src.access in MIRROR_ACCESS else src.name
    return DERIVE_KEY_PREFIX + who, DERIVE_CONTROL_PREFIX + who


def source_tags(tags: list[str]) -> set[str]:
    """The `source:*` tags among `tags`."""
    return {t for t in tags if t.startswith(SOURCE_TAG_PREFIX)}


def source_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """The `source_*` keys of a document's `metadata`: what a sync records about its
    copy (the source, the revision, the item's link and change time, for an assigned
    source's upload or an MCP worker copy the host's id, and for an upload the
    uploader)."""
    return {key: value for key, value in metadata.items() if key.startswith("source_")}


def parse_config(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    """The stored form of `config` for `kind`; BadConfigError when unusable."""
    if kind == "gdrive":
        return _gdrive_config(config)
    if kind == "linear":
        return _linear_config(config)
    if kind == "notion":
        return _notion_config(config)
    if kind == "recording":
        return _recording_config(config)
    if kind == "slack":
        raise BadConfigError(
            "a slack source takes channel items or links, not config; backfill_days is its "
            "own field"
        )
    if kind == "github":
        raise BadConfigError("a github source takes repository items, not config")
    raise BadConfigError(f"no config rule for kind {shown(kind)}")


def _gdrive_config(config: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(config) - {"folder_ids", "include"})
    if unknown:
        raise BadConfigError(f"unknown config {unknown_keys(unknown)}")
    folder_ids = config.get("folder_ids")
    if not isinstance(folder_ids, list) or not folder_ids:
        raise BadConfigError("config.folder_ids: a list of 1 to 20 folder ids")
    folders: list[str] = []
    for folder in folder_ids:
        if not isinstance(folder, str) or not _FOLDER_ID_RE.fullmatch(folder):
            raise BadConfigError(
                f"config.folder_ids: {shown(folder)} is not a folder id (letters, digits, - and _)"
            )
        if folder not in folders:
            folders.append(folder)
    if len(folders) > MAX_FOLDERS:
        raise BadConfigError(f"config.folder_ids: at most {MAX_FOLDERS} folders")
    include = parse_include(config.get("include", list(GDRIVE_DEFAULT_INCLUDE)), "config.include")
    return {"folder_ids": folders, "include": include}


def parse_include(include: Any, where: str = "include") -> list[str]:
    """A `gdrive` source's file kinds, in the table's own order, so two equal
    configs store the same text; BadConfigError when unusable."""
    if not isinstance(include, list) or not include:
        raise BadConfigError(f"{where}: a list of " + ", ".join(_INCLUDE_KINDS))
    # Type first: a list or an object element is unhashable for the membership test.
    bad = [k for k in include if not isinstance(k, str) or k not in _INCLUDE_KINDS]
    if bad:
        raise BadConfigError(f"{where}: {shown(bad[0])} is not one of " + ", ".join(_INCLUDE_KINDS))
    return [k for k in _INCLUDE_KINDS if k in include]


def _linear_config(config: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(config) - {"project_ids"})
    if unknown:
        raise BadConfigError(f"unknown config {unknown_keys(unknown)}")
    project_ids = config.get("project_ids")
    if not isinstance(project_ids, list) or not project_ids:
        raise BadConfigError("config.project_ids: a list of 1 to 20 project ids")
    projects: list[str] = []
    for project in project_ids:
        # Lower-cased: a document's project is compared with these ids as the API
        # reports them.
        value = project.strip().lower() if isinstance(project, str) else project
        if not isinstance(value, str) or not TRACKER_ID_RE.fullmatch(value):
            raise BadConfigError(
                f"config.project_ids: {shown(project)} is not a project id (a UUID)"
            )
        if value not in projects:
            projects.append(value)
    if len(projects) > MAX_PROJECTS:
        raise BadConfigError(f"config.project_ids: at most {MAX_PROJECTS} projects")
    return {"project_ids": projects}


def _page_store_ids(config: dict[str, Any], key: str) -> list[str]:
    raw = config.get(key, [])
    if not isinstance(raw, list):
        raise BadConfigError(f"config.{key}: a list of ids")
    ids: list[str] = []
    for value in raw:
        normal = page_store_id(value) if isinstance(value, str) else ""
        if not normal:
            raise BadConfigError(f"config.{key}: {shown(value)} is not an id (32 hex digits)")
        if normal not in ids:
            ids.append(normal)
    return ids


def page_store_id(value: str) -> str:
    """The dashed lower-case form, as the API answers it, of a page store's page, database
    or user id given with or without dashes, in any case; "" for a value that is none."""
    hexes = value.strip().lower().replace("-", "")
    if not re.fullmatch(r"[0-9a-f]{32}", hexes):
        return ""
    return f"{hexes[:8]}-{hexes[8:12]}-{hexes[12:16]}-{hexes[16:20]}-{hexes[20:]}"


def _notion_config(config: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(config) - {"page_ids", "database_ids"})
    if unknown:
        raise BadConfigError(f"unknown config {unknown_keys(unknown)}")
    pages = _page_store_ids(config, "page_ids")
    databases = _page_store_ids(config, "database_ids")
    if not 1 <= len(pages) + len(databases) <= MAX_PAGE_STORE_IDS:
        raise BadConfigError(
            f"config.page_ids and config.database_ids: 1 to {MAX_PAGE_STORE_IDS} ids in all"
        )
    return {"page_ids": pages, "database_ids": databases}


def _recording_config(config: dict[str, Any]) -> dict[str, Any]:
    return recording_scope.stored(recording_scope.parse(config)[0])


def parse_items(
    kind: str, items: list[Any], where: str = "items", *, private: bool = False
) -> list[dict[str, Any]]:
    """The stored form of `items` for `kind`, duplicates dropped (a later item of the
    same type and id replaces the earlier one); BadConfigError when unusable, naming
    the field the caller sent them in (`where`). It does not count them: the op does, once
    short ids are resolved. A Slack source takes one follow item and one propose item at
    most; one that reads private channels (`private`) takes their G ids too."""
    parsed = unique_items(
        [_item(kind, raw, f"{where}[{n}]", private=private) for n, raw in enumerate(items)]
    )
    for single in ("follow", "propose"):
        if sum(i["type"] == single for i in parsed) > 1:
            raise BadConfigError(f"{where}: one {single} item per source")
    return parsed


def unique_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`items` with a later one of the same type and id replacing an earlier one."""
    found: dict[str, dict[str, Any]] = {}
    for item in items:
        key = item_key(item)
        found.pop(key, None)  # re-inserted, so a later item also takes the later place
        found[key] = item
    return list(found.values())


def check_filters(items: list[dict[str, Any]], include: list[str]) -> None:
    """Refuse a filter whose `kinds` share none with `include`: it would list nothing on
    every turn."""
    for item in items:
        if item["type"] == "filter" and "kinds" in item and not set(item["kinds"]) & set(include):
            kinds = ", ".join(item["kinds"])
            raise BadConfigError(f"a filter's kinds ({kinds}): none of them is in include")


def max_items(kind: str) -> int:
    """Items a source of `kind` holds, at most. A tracker or page-store turn reads every
    item on every pass and its listing has no pass-time bound, so those keep their 20; a
    `gdrive` turn stops at the pass deadline between walk levels and between items, though
    it walks its recursive folders and reads each `file` item's metadata on every pass."""
    limits = {"linear": MAX_PROJECTS, "notion": MAX_PAGE_STORE_IDS, "slack": MAX_SLACK_CHANNELS}
    return limits.get(kind, MAX_ITEMS)


def item_bounds(kind: str) -> str:
    """How many items a source of `kind` takes, as a refusal of none names it."""
    if kind == "linear":
        return (
            f"1 to {MAX_PROJECTS} project items, 1 to {MAX_TEAMS} team items or one workspace item"
        )
    if kind == "notion":
        return (
            f"1 to {MAX_PAGE_STORE_IDS} page and database items, or one workspace item with up "
            f"to {MAX_NOTION_EXCLUSIONS} exclusion items"
        )
    return f"1 to {max_items(kind)} items"


def named_count(items: Sequence[Mapping[str, Any]]) -> int:
    """How many things `items` (each once) name at least: a short id and an id may name
    the same project."""
    slugs = sum(1 for i in items if "slug_id" in i)
    return max(len(items) - slugs, slugs)


def check_item_counts(kind: str, items: Sequence[Mapping[str, Any]], where: str) -> None:
    """BadConfigError naming `where` when `items` name more than a source of `kind` holds:
    a tracker source's projects, teams and workspace each up to their own bound
    (`LINEAR_ITEM_BOUNDS`), any other kind's items up to `max_items` in all. Before short
    ids resolve the count is a lower bound (`named_count`)."""
    if kind == "notion":
        # Exclusions count against their own bound (`notion_item_rules`).
        items = [i for i in items if i.get("type") not in NOTION_EXCLUSIONS]
    if kind != "linear":
        if named_count(items) > max_items(kind):
            raise BadConfigError(f"{where}: at most {max_items(kind)} items for a {kind} source")
        return
    for item_type, bound in LINEAR_ITEM_BOUNDS.items():
        if named_count([i for i in items if i.get("type") == item_type]) > bound:
            noun = "item" if bound == 1 else "items"
            raise BadConfigError(f"{where}: at most {bound} {item_type} {noun} for a linear source")


def check_tracker_items(items: Sequence[Mapping[str, Any]], *, credential_mode: str) -> None:
    """BadConfigError for tracker items no source reads together: a team or the workspace
    on a source that does not hold its own credential, either beside projects, or the
    workspace beside teams."""
    types = {i.get("type") for i in items}
    if not types & {"team", "workspace"}:
        return
    if credential_mode != "shared":
        raise BadConfigError(
            "team and workspace items need a shared source; a connected source reads projects"
        )
    if "project" in types:
        raise BadConfigError(
            "a source reads projects or teams, not both; a team or workspace source reads "
            "project documents with include documents"
        )
    if {"team", "workspace"} <= types:
        raise BadConfigError(
            "a workspace item reads every team the credential sees; remove the team items"
        )


def notion_item_rules(items: Sequence[Mapping[str, Any]], *, credential_mode: str) -> None:
    """BadConfigError for page store items no source reads together: more than one
    workspace item, a workspace item beside pages or databases, an exclusion with no
    workspace item, more than MAX_NOTION_EXCLUSIONS exclusions, no item that reads pages,
    or a workspace item or an exclusion on a source that does not hold its own token."""
    types = [str(i.get("type") or "") for i in items]
    workspaces = types.count("workspace")
    exclusions = sum(t in NOTION_EXCLUSIONS for t in types)
    if workspaces > 1:
        raise BadConfigError("items: one workspace item at most")
    if workspaces and {"page", "database"} & set(types):
        raise BadConfigError(
            "items: a workspace item reads every shared page; remove the page and database items"
        )
    if exclusions and not workspaces:
        raise BadConfigError("items: exclusions apply to a workspace item")
    if exclusions > MAX_NOTION_EXCLUSIONS:
        raise BadConfigError(f"items: at most {MAX_NOTION_EXCLUSIONS} exclusion items")
    if not {"page", "database", "workspace"} & set(types):
        raise BadConfigError("items: a page, a database or a workspace")
    if (workspaces or exclusions) and credential_mode != "shared":
        raise BadConfigError(
            "items: a workspace item reads with a shared integration token; a connected "
            "account reads its own pages"
        )


def item_key(item: Mapping[str, Any]) -> str:
    """What makes two items the same: type and id, a tracker team's key before it is
    resolved, the one workspace item by its type, or a filter's every field."""
    if "id" in item:
        return f"{item['type']}:{item['id']}"
    if "slug_id" in item:
        return f"{item['type']}:slug:{item['slug_id']}"
    if item.get("type") == "team" and "key" in item:
        return f"team:key:{item['key']}"
    if item.get("type") == "workspace":
        return "workspace"  # a source holds one: sent again, it replaces the held one
    return json.dumps(item, sort_keys=True)


def _item(kind: str, raw: Any, where: str, *, private: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise BadConfigError(f"{where}: an object with a `type`")
    types = ITEM_FIELDS[kind]
    item_type = raw.get("type")
    if not isinstance(item_type, str) or item_type not in types:
        raise BadConfigError(f"{where}.type: one of " + ", ".join(types))
    unknown = sorted(set(raw) - types[item_type] - {"type"})
    if unknown:
        raise BadConfigError(f"{where}: unknown {unknown_keys(unknown)}")
    if item_type == "filter":
        return _filter_item(raw, where)
    if item_type == "project":
        return _project_item(raw, where)
    if item_type == "channel":
        return _channel_item(raw, where, private=private)
    if item_type == "follow":
        return _follow_item(raw, where)
    if item_type == "repository":
        return _repository_item(raw, where)
    if item_type == "team":
        return _team_item(raw, where)
    if item_type == "workspace" and kind == "linear":
        return {"type": "workspace"} | _include_field(raw, where)
    if item_type == "propose":
        return _propose_item(raw, where, private=private)
    item_id = raw.get("id")
    if kind == "notion" and item_type == "workspace":
        return {"type": "workspace"}
    if item_type == "exclude_data_source":
        from server.knowledge.domain.source_links import notion_id  # it imports this module

        normal = notion_id(item_id) if isinstance(item_id, str) else ""
        if not normal:
            raise BadConfigError(
                f"{where}.id: exclude_data_source: a data source id or a link to it, not "
                f"{shown(item_id)}"
            )
        return {"type": item_type, "id": normal}
    if item_type in ("page", "database", "exclude_creator"):
        normal = page_store_id(item_id) if isinstance(item_id, str) else ""
        if not normal:
            raise BadConfigError(f"{where}.id: {shown(item_id)} is not an id (32 hex digits)")
        return {"type": item_type, "id": normal}
    if not isinstance(item_id, str) or not _FOLDER_ID_RE.fullmatch(item_id):
        raise BadConfigError(
            f"{where}.id: {shown(item_id)} is not an id (letters, digits, - and _)"
        )
    if item_type != "folder":
        return {"type": item_type, "id": item_id}
    recursive = raw.get("recursive", False)
    if not isinstance(recursive, bool):
        raise BadConfigError(f"{where}.recursive: true or false")
    return {"type": "folder", "id": item_id, "recursive": recursive}


def _project_item(raw: dict[str, Any], where: str) -> dict[str, Any]:
    if ("id" in raw) == ("slug_id" in raw):
        raise BadConfigError(f"{where}: an `id` (a UUID) or a `slug_id`, not both")
    if "slug_id" in raw:
        slug_id = raw["slug_id"]
        value = slug_id.strip().lower() if isinstance(slug_id, str) else ""
        if not _PROJECT_SLUG_ID_RE.fullmatch(value):
            raise BadConfigError(f"{where}.slug_id: {shown(slug_id)} is not a project's short id")
        return {"type": "project", "slug_id": value}
    project = raw["id"]
    value = project.strip().lower() if isinstance(project, str) else ""
    if not TRACKER_ID_RE.fullmatch(value):
        raise BadConfigError(f"{where}.id: {shown(project)} is not a project id (a UUID)")
    return {"type": "project", "id": value}


def _team_item(raw: dict[str, Any], where: str) -> dict[str, Any]:
    """A tracker team by its id (a UUID, lower-cased) or its key (upper-cased), which
    `source_probes.resolve` turns into its id before it is stored."""
    if ("id" in raw) == ("key" in raw):
        raise BadConfigError(f"{where}: a team's `id` (a UUID) or its `key`, not both")
    if "key" in raw:
        key = raw["key"]
        value = key.strip().upper() if isinstance(key, str) else ""
        if not _TEAM_KEY_RE.fullmatch(value):
            raise BadConfigError(
                f"{where}.key: {shown(key)} is not a team key (1 to 16 letters, digits, - or _)"
            )
        return {"type": "team", "key": value} | _include_field(raw, where)
    team = raw["id"]
    value = team.strip().lower() if isinstance(team, str) else ""
    if not TRACKER_ID_RE.fullmatch(value):
        raise BadConfigError(f"{where}.id: {shown(team)} is not a team id (a UUID)")
    return {"type": "team", "id": value} | _include_field(raw, where)


def parse_data_sets(raw: Any, where: str) -> list[str]:
    """A tracker item's `include`: a non-empty list of distinct LINEAR_DATA_SETS, stored in
    their order; BadConfigError naming `where` and the values it takes."""
    if (
        not isinstance(raw, list)
        or not raw
        or not all(isinstance(d, str) and d in LINEAR_DATA_SETS for d in raw)
        or len(set(raw)) != len(raw)
    ):
        raise BadConfigError(
            f"{where}: a list of distinct data sets, each one of " + ", ".join(LINEAR_DATA_SETS)
        )
    return [d for d in LINEAR_DATA_SETS if d in raw]


def _include_field(raw: dict[str, Any], where: str) -> dict[str, Any]:
    """A tracker item's `include` as stored: left out when it names the default data sets,
    so an item sent with them and one sent without are the same item."""
    if "include" not in raw:
        return {}
    include = parse_data_sets(raw["include"], f"{where}.include")
    return {} if tuple(include) == LINEAR_DEFAULT_INCLUDE else {"include": include}


def item_data_sets(item: Mapping[str, Any]) -> tuple[str, ...]:
    """The data sets a tracker team or workspace item reads: its `include`, else the
    default ones."""
    include = item.get("include")
    return tuple(include) if isinstance(include, list) else LINEAR_DEFAULT_INCLUDE


def data_sets(src: KnowledgeSource) -> tuple[str, ...]:
    """The data sets a tracker source's team and workspace items read between them, in
    LINEAR_DATA_SETS order; none for a source of project items or of another kind."""
    if src.kind != "linear":
        return ()
    named = {
        d for i in src.items if i.get("type") in ("team", "workspace") for d in item_data_sets(i)
    }
    return tuple(d for d in LINEAR_DATA_SETS if d in named)


def names_teams(items: Iterable[Mapping[str, Any]]) -> bool:
    """Whether tracker `items` name a team or the workspace, whose issues a turn reads,
    rather than projects."""
    return any(i.get("type") in ("team", "workspace") for i in items)


def reads_issues(src: KnowledgeSource) -> bool:
    """Whether `src` is a tracker source of team or workspace items, whose turn reads its
    teams' issues and the other data sets they name, rather than projects' documents."""
    return src.kind == "linear" and names_teams(src.items)


def channel_ids(values: Iterable[str]) -> list[str]:
    """Slack channel ids as a source's items hold them: stripped, upper-cased, each once,
    in the order given."""
    return list(dict.fromkeys(v.strip().upper() for v in values))


def _channel_item(raw: dict[str, Any], where: str, *, private: bool = False) -> dict[str, Any]:
    """A Slack channel by its id, upper-cased; a `read_from` sent back as list answers it
    is dropped."""
    channel = raw.get("id")
    value = channel.strip().upper() if isinstance(channel, str) else ""
    if private and not PRIVATE_CHANNEL_ID_RE.fullmatch(value):
        raise BadConfigError(
            f"{where}.id: {shown(channel)} is not a channel id (C or G, then capitals and digits)"
        )
    if not private and not SLACK_CHANNEL_ID_RE.fullmatch(value):
        raise BadConfigError(
            f"{where}.id: {shown(channel)} is not a public channel id (C followed by capitals "
            "and digits)"
        )
    return {"type": "channel", "id": value}


def _follow_item(raw: dict[str, Any], where: str) -> dict[str, Any]:
    """A Slack follow item: the joined channels whose names an `include` pattern matches
    (every one without it) and no `exclude` pattern does, each list lower-cased, each
    pattern once, in the order given."""
    item: dict[str, Any] = {"type": "follow"}
    for key in ("include", "exclude"):
        globs = raw.get(key, [])
        if (
            not isinstance(globs, list)
            or len(globs) > MAX_FOLLOW_GLOBS
            or not all(isinstance(g, str) and _GLOB_RE.fullmatch(g.strip().lower()) for g in globs)
        ):
            raise BadConfigError(
                f"{where}.{key}: at most {MAX_FOLLOW_GLOBS} patterns of 1 to {MAX_GLOB_CHARS} "
                "characters: a-z, 0-9, -, _, * and ?"
            )
        item[key] = list(dict.fromkeys(g.strip().lower() for g in globs))
    return item


def _repository_item(raw: dict[str, Any], where: str) -> dict[str, Any]:
    """A GitHub repository by its owner and name, its `id` the two lower-cased as
    `<owner>/<name>`; an item that names neither takes them from its `id`. A sent `id`
    must name the same repository. Each ignore list is stripped, each entry once whatever
    its case, and stored lower-cased: GitHub compares labels and logins without case.
    `pulls` (its change requests become documents too) is stored only when true, so an
    item sent with it false and one sent without are the same item; `boards` (the numbers
    of the owner's boards whose items are read) only when it names one, sorted, each once."""
    owner, name, sent = raw.get("owner"), raw.get("name"), raw.get("id")
    if owner is None and name is None and isinstance(sent, str) and sent.count("/") == 1:
        owner, name = sent.split("/")
    full = f"{owner}/{name}" if isinstance(owner, str) and isinstance(name, str) else ""
    try:
        github_values.repository(full)
    except github_values.FeedInputError:
        raise BadConfigError(f"{where}: owner and name of a GitHub repository") from None
    key = full.lower()
    if sent is not None and (not isinstance(sent, str) or sent.lower() != key):
        raise BadConfigError(f"{where}.id: {shown(sent)} is not {owner}/{name}")
    item: dict[str, Any] = {"type": "repository", "id": key, "owner": owner, "name": name}
    for listed in IGNORE_LISTS:
        if listed in raw:
            item[listed] = _ignore_list(raw[listed], f"{where}.{listed}")
    pulls = raw.get("pulls", False)
    if not isinstance(pulls, bool):
        raise BadConfigError(f"{where}.pulls: true or false")
    if pulls:
        item["pulls"] = True
    if boards := _board_numbers(raw.get("boards", []), f"{where}.boards"):
        item["boards"] = boards
    return item


def _board_numbers(raw: Any, where: str) -> list[int]:
    """A repository item's board numbers as stored: sorted, each once. The source's own
    bound (`knowledge_boards_per_source_max`) is checked over every item together."""
    if not isinstance(raw, list) or not all(
        type(n) is int and 1 <= n <= MAX_BOARD_NUMBER for n in raw
    ):
        raise BadConfigError(f"{where}: a list of board numbers, each 1 to {MAX_BOARD_NUMBER}")
    return sorted(set(raw))


def _ignore_list(raw: Any, where: str) -> list[str]:
    """An ignore list as stored: stripped, lower-cased, each entry once, in the order
    given."""
    if not isinstance(raw, list) or len(raw) > MAX_IGNORE_ENTRIES:
        raise BadConfigError(f"{where}: a list of at most {MAX_IGNORE_ENTRIES} entries")
    if not all(isinstance(e, str) for e in raw):
        raise BadConfigError(f"{where}: each entry a string of 1 to {MAX_IGNORE_CHARS} characters")
    entries = [e.strip().lower() for e in raw]
    if not all(0 < len(e) <= MAX_IGNORE_CHARS for e in entries):
        raise BadConfigError(f"{where}: each entry 1 to {MAX_IGNORE_CHARS} characters")
    return list(dict.fromkeys(entries))


def _propose_item(raw: dict[str, Any], where: str, *, private: bool) -> dict[str, Any]:
    """A Slack propose item: the public channels whose names an `include` pattern matches
    and no `exclude` pattern does, checked as a follow item's patterns are. A source of
    private channels takes none: it offers public channels. A removal names the item by
    its type alone, so the include pattern an add or update needs is checked there
    (`require_propose_patterns`)."""
    if private:
        raise BadConfigError(
            f"{where}: a propose item offers public channels, which a source of private "
            "channels does not read"
        )
    return {**_follow_item(raw, where), "type": "propose"}


def require_propose_patterns(items: Iterable[Mapping[str, Any]], where: str) -> None:
    """Refuse a propose item an add or update sets without an include pattern: a rule
    that names no channel would offer every public channel of the workspace. The refusal
    names the field (`where`) without an index, as the items are checked once parsed and
    de-duplicated (`parse_items`), which can move one."""
    if any(item.get("type") == "propose" and not item.get("include") for item in items):
        raise BadConfigError(f"{where}: a propose item's include names at least one pattern")


def channel_items(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A Slack source's channel items, in order: neither its follow nor its propose item."""
    return [dict(i) for i in items if i.get("type") == "channel"]


def probed_items(kind: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The items a probe of a source of `kind` samples from: a slack source's channel
    items, since its follow item's channels are checked by each sync turn; a page store
    source's items but its exclusions, which are no readable thing and are checked on an
    add or update alone (one whose data source is gone since keeps nothing out); every
    item of any other kind."""
    if kind == "slack":
        return channel_items(items)
    if kind == "notion":
        return [i for i in items if i.get("type") not in NOTION_EXCLUSIONS]
    return items


def single_item(items: Iterable[Mapping[str, Any]], kind: str) -> dict[str, Any] | None:
    """A Slack source's one item of type `kind` (`follow` or `propose`), None when it
    holds none."""
    return next((dict(i) for i in items if i.get("type") == kind), None)


def follow_item(items: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """A Slack source's follow item, None when it holds none."""
    return single_item(items, "follow")


def propose_item(items: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """A Slack source's propose item, None when it holds none."""
    return single_item(items, "propose")


def _filter_item(raw: dict[str, Any], where: str) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "filter"}
    if "name_contains" in raw:
        name = raw["name_contains"]
        if not isinstance(name, str) or not _NAME_FRAGMENT_RE.fullmatch(name.strip()):
            raise BadConfigError(f"{where}.name_contains: 1 to 100 printable characters")
        item["name_contains"] = name.strip()
    if "kinds" in raw:
        kinds = raw["kinds"]
        if (
            not isinstance(kinds, list)
            or not kinds
            or not all(isinstance(k, str) and k in _INCLUDE_KINDS for k in kinds)
        ):
            raise BadConfigError(f"{where}.kinds: a list of " + ", ".join(_INCLUDE_KINDS))
        item["kinds"] = [k for k in _INCLUDE_KINDS if k in kinds]
    if "modified_after" in raw:
        when = raw["modified_after"]
        if not isinstance(when, str) or not _valid_date(when):
            raise BadConfigError(f"{where}.modified_after: a date, YYYY-MM-DD")
        item["modified_after"] = when
    if "in" in raw:
        folder = raw["in"]
        if not isinstance(folder, str) or not _FOLDER_ID_RE.fullmatch(folder):
            raise BadConfigError(f"{where}.in: a folder id (letters, digits, - and _)")
        item["in"] = folder
    if len(item) == 1:
        raise BadConfigError(
            f"{where}: a filter names at least one of name_contains, kinds, modified_after, in"
        )
    return item


def _valid_date(value: str) -> bool:
    if not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def items_from_config(kind: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    """The items the id-list `config` of `kind` names, in its order; [] for a kind
    without items. The config was checked when it was stored."""
    if kind == "gdrive":
        return [
            {"type": "folder", "id": f, "recursive": False} for f in config.get("folder_ids") or []
        ]
    if kind == "notion":
        return [{"type": "page", "id": p} for p in config.get("page_ids") or []] + [
            {"type": "database", "id": d} for d in config.get("database_ids") or []
        ]
    if kind == "linear":
        return [{"type": "project", "id": p} for p in config.get("project_ids") or []]
    return []


def config_from_items(
    kind: str, items: list[dict[str, Any]], include: list[str]
) -> dict[str, Any] | None:
    """The id-list config form of `items` (at most `max_items(kind)`, as the ops count
    them), or None when it cannot hold them (`fits_id_list`)."""
    if not fits_id_list(kind, items):
        return None
    ids = [str(item["id"]) for item in items]
    if kind == "gdrive":
        return {"folder_ids": ids, "include": list(include)}
    if kind == "notion":
        return {
            "page_ids": item_ids(items, "page"),
            "database_ids": item_ids(items, "database"),
        }
    return {"project_ids": ids}


def fits_id_list(kind: str, items: list[dict[str, Any]]) -> bool:
    """Whether the id-list config form holds `items`: not when an item is a gdrive item
    other than a plain folder, there are more folders than the form holds, a project is
    named only by its short id, a tracker item is a team or the workspace, whose ids an
    older build would read as projects, or a page store item is neither a page nor a
    database."""
    if not items or not all(item.get("id") for item in items):
        return False
    if kind == "gdrive":
        plain = all(i["type"] == "folder" and not i.get("recursive") for i in items)
        return plain and len(items) <= MAX_FOLDERS
    if kind == "linear":
        return all(i["type"] == "project" for i in items)
    return kind == "notion" and all(i["type"] in ("page", "database") for i in items)


def item_ids(items: list[dict[str, Any]], item_type: str) -> list[str]:
    """The ids of the items of one type, in order."""
    return [str(i["id"]) for i in items if i["type"] == item_type and i.get("id")]


def unread_file_note(mime: str) -> str:
    """Why a `file` item of the store's type `mime` lists nothing."""
    if mime == _FOLDER_MIME:
        return "a folder; add it as a folder item"
    if mime in GDRIVE_MIME_TYPES.values() or media_kind_of(mime):
        return "not a kind the source's include names; name its kind in include"
    return f"{shown(mime)} is a type the sync does not read"


def include_mime_types(include: list[str], kinds: list[str] | None = None) -> list[str]:
    """The exact file types `include` names, narrowed to a filter's `kinds` when given; a
    media kind names a prefix (`include_media_prefixes`), not a type."""
    return [
        GDRIVE_MIME_TYPES[k]
        for k in include
        if k in GDRIVE_MIME_TYPES and (kinds is None or k in kinds)
    ]


def include_media_prefixes(include: list[str], kinds: list[str] | None = None) -> list[str]:
    """The media-type prefixes of the media kinds `include` names, narrowed to a filter's
    `kinds` when given."""
    return [
        GDRIVE_MEDIA_KINDS[k]
        for k in include
        if k in GDRIVE_MEDIA_KINDS and (kinds is None or k in kinds)
    ]


def media_kind_of(mime: str) -> str:
    """The media kind (`audio`, `video`) a store type falls under; '' for any other."""
    return next((k for k, prefix in GDRIVE_MEDIA_KINDS.items() if mime.startswith(prefix)), "")


def reads_mime(mime: str, mime_types: Sequence[str], prefixes: Sequence[str]) -> bool:
    """Whether a Drive listing of the exact `mime_types` and the media-type `prefixes`
    (`include_mime_types`, `include_media_prefixes`) reads a file of the store's type
    `mime`."""
    return mime in mime_types or mime.startswith(tuple(prefixes))


def include_in(config: dict[str, Any]) -> list[str]:
    """The file kinds a `gdrive` config reads: its `include`, or the default."""
    return list(config.get("include") or GDRIVE_DEFAULT_INCLUDE)


def stored_items(raw: str) -> list[dict[str, Any]]:
    """A row's stored items, or [] (the source's config names them)."""
    try:
        data = json.loads(raw or "[]")
    except (ValueError, RecursionError):
        return []
    return [i for i in data if isinstance(i, dict)] if isinstance(data, list) else []


def options_in(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    """The options alone of a config, without the ids its items came from."""
    if kind in ("recording", "slack"):
        return config
    return {"include": include_in(config)} if kind == "gdrive" else {}


def worker_source_marker(source_kind: str, legacy_kind: str, mode: str) -> bool:
    """Recognize any marker on the raw columns, as `WORKER_HISTORY` does; a partially
    written worker row is never native."""
    return WORKER_KIND in (source_kind, legacy_kind) or mode == "worker"


def is_worker_source(src: KnowledgeSource) -> bool:
    return src.worker_history is not None or worker_source_marker(
        src.kind, legacy_kind="", mode=src.credential_mode
    )


def always_withholds(src: KnowledgeSource) -> bool:
    """Whether reads leave the source's copies out once its deletion clock is past its
    bound, whatever its admin chose: a mirrored source's, each judged by its listing, and
    a worker's, judged by its copy stamps. A native source's documents in its namespace
    are left out only when its admin chose to withhold them."""
    return src.access != NAMESPACE_ACCESS or is_worker_source(src)


def wire_kind(src: KnowledgeSource) -> str:
    """The kind a source's listings answer: any worker marker reads as `mcp`, so a client
    can tell every worker row apart."""
    return WORKER_KIND if is_worker_source(src) else src.kind


# The migration that adds `worker_subject`: an assigned source is written only once
# every live process runs it.
ASSIGNED_SOURCE_MIGRATION = 124
# The migration that adds a source's `tier` and `tier_override`: a source takes a tier
# only once every live process runs it, since an older build's rewrite of the row drops
# both and would let a held source sync.
TIER_MIGRATION: Final = 424
# The fields that name the source an update addresses, not a change of it.
SOURCE_KEY_FIELDS: Final = frozenset({"org", "namespace", "name"})


def changed_fields(input: BaseModel) -> set[str]:
    """The fields an update sends beside the source's key. A sent field counts unless its
    value is the field's default, so `paused: false` counts (its default is None) while
    `add_items: []` does not."""
    fields = type(input).model_fields
    return {
        f
        for f in input.model_fields_set - SOURCE_KEY_FIELDS
        if getattr(input, f) != fields[f].get_default(call_default_factory=True)
    }


def changed_alone(input: BaseModel, own: Collection[str], *, reason: str) -> None:
    """A 422 with `reason` when `input` changes a field outside `own` (`changed_fields`):
    `own` is set in a call of its own."""
    if others := sorted(changed_fields(input) - set(own)):
        mine = " and ".join(sorted(set(own) & input.model_fields_set))
        raise ValidationError(
            f"Not saved: change {mine} alone; send {', '.join(others)} in a separate update.",
            reason=reason,
            fields=others,
        )


def same_registration(row: KnowledgeSource, held: KnowledgeSource) -> KnowledgeSource:
    """`row`, a registration encoded again from what a change sends, as the next version of
    `held`: the held id, creation, tier and tier override carry on, since no encoder is sent
    them. An owner erasure whose cutoff covered the registration still covers it, and a
    source held for its tier stays held. Every writer that encodes a held source's row
    again writes it through this."""
    return replace(
        row,
        source_id=held.source_id,
        created_at=held.created_at,
        created_by=held.created_by,
        tier=held.tier,
        tier_override=held.tier_override,
    )


def retired(src: KnowledgeSource, pending_delete: bool) -> KnowledgeSource:
    """The inactive row a retired source leaves. It holds no credential, no `reads_as`
    mapping, whose principals name people, and no audience admission, whose bindings name
    their accountable people, and a crawl's selected addresses, approval and registrant go
    with it: retirement needs none. Its tier stays, and its tier override, an admin's
    reason, goes."""
    row = replace(
        src,
        active=False,
        credential_enc="",
        secret_enc="",
        pending_delete=pending_delete,
        reads_as={},
        reads_as_unread=False,
        audience_admission=(),
        audience_admission_unread=False,
        tier_override="",
    )
    history = src.worker_history
    if history is not None:
        options = history.options_json
        for key, empty in ((READS_AS, {}), (AUDIENCE_ADMISSION, [])):
            if key in json_object(options):
                options = with_option(options, key, empty)
        if options != history.options_json:
            row = replace(row, worker_history=replace(history, options_json=options))
    if src.credential_mode == "crawl":
        row = replace(row, crawl_options={}, approval_enc="", registrant_subject="")
    return row


def accountable_forgotten(
    src: KnowledgeSource, spellings: Collection[str]
) -> KnowledgeSource | None:
    """The row a user erasure leaves of `src` whose audience admission names one of the
    lower-cased `spellings` as a binding's accountable person: `audience_admission.ERASED`
    in their place, in the field and, for a worker row, in its history options; the
    bindings stay and admit nothing. None when no binding names them."""
    if not audience_admission.names_accountable(src.audience_admission, spellings):
        return None
    enrolments = audience_admission.accountable_erased(src.audience_admission, spellings)
    row = replace(src, audience_admission=enrolments)
    if (history := src.worker_history) is not None:
        options = with_option(
            history.options_json, AUDIENCE_ADMISSION, audience_admission.stored(enrolments)
        )
        row = replace(row, worker_history=replace(history, options_json=options))
    return row


def is_assigned(src: KnowledgeSource) -> bool:
    """Whether `src` is a source an administrator assigned to a worker subject, whose
    copies live in the namespace itself, or with `MIRRORED_ACCESS` in its mirror, each
    read by the readers its upload's access list admits. A row a build without the column
    rewrote has no subject and is not one."""
    return (
        src.credential_mode == "worker"
        and src.access in (NAMESPACE_ACCESS, MIRRORED_ACCESS)
        and src.worker_subject != ""
    )


# The `AccessRefused` reason of a list past the deployment's entry cap.
TOO_MANY_ENTRIES: Final = "too_many_entries"


class AccessRefused(ValueError):
    """A write's access list does not fit its source, for `reason`: `absent` (a mirrored
    source's write with no list), `too_many_entries` and `checked_at` (a list it cannot
    store), `namespace_source` (a list sent for a source every reader of its namespace
    reads)."""

    def __init__(
        self, reason: Literal["absent", "too_many_entries", "checked_at", "namespace_source"]
    ) -> None:
        super().__init__(reason)
        self.reason = reason


def write_home(src: KnowledgeSource, access: AccessList | None) -> tuple[str, str]:
    """Where a write of `src` carrying the list `access` lands, and the tag that makes it
    the source's (`home`). A namespace source refuses a list and a mirrored source a write
    without one, before its mirror is read, which the caller sets."""
    if src.access == NAMESPACE_ACCESS and access is not None:
        raise AccessRefused("namespace_source")
    if src.access == MIRRORED_ACCESS and access is None:
        raise AccessRefused("absent")
    return home(src)


def served(src: KnowledgeSource) -> bool:
    """Whether this build serves `src`: one shown to every reader of its namespace. A
    mirrored one, or any `access` a later build writes, is that build's."""
    return (
        src.credential_mode == "shared"
        and src.access == NAMESPACE_ACCESS
        and not is_worker_source(src)
    )


def takes_unfurl(src: KnowledgeSource) -> bool:
    """Whether `src` may unfurl links to its listed hosts (`server.knowledge.domain.
    unfurl`): one this build serves, or one assigned to a worker subject, whose puts
    unfurl. A sync-written mirrored source unfurls nothing."""
    return served(src) or is_assigned(src)


def governed(src: KnowledgeSource) -> bool:
    """Whether a source takes exclusions and document rules: one this build serves, or a
    mirrored source the sync worker writes into its namespace's mirror (`mirror_synced`).
    Its copies live at `home(src)`."""
    return served(src) or mirror_synced(src)


def retention_governed(src: KnowledgeSource) -> bool:
    """Whether a source takes retention: one this build serves, or one assigned to a worker
    subject whose copies live in the namespace itself, which also takes the first-run
    backfill window. A mirrored source takes neither: the governance pass reads the
    source's namespace."""
    return served(src) or (is_assigned(src) and src.access == NAMESPACE_ACCESS)


def mirror_synced(src: KnowledgeSource) -> bool:
    """Whether `src`'s copies live in its namespace's mirror, written by the sync worker:
    an observed source (`is_observed`), which its presenters' own accounts list, a mirrored
    folder-store source, a person's connected page/project source, a chat source whose
    private channels are read for their members, a tracker source whose private teams are
    read for their members, or a recording source whose meetings are read by their
    attendees."""
    if is_worker_source(src):
        return False
    if is_observed(src):
        return True
    return src.access == MIRRORED_ACCESS and (
        (src.kind == "gdrive" and src.credential_mode in {"shared", "connected", "crawl"})
        or (src.credential_mode == "connected" and src.kind in {"notion", "linear"})
        or (src.kind in ("slack", "linear", "recording") and src.credential_mode == "shared")
    )


def is_observed(src: KnowledgeSource) -> bool:
    """Whether `src` is an observed native source holding its own credential: its copies
    live in its namespace's mirror, each read by the presenters whose own complete listing
    held it. Its presenters' own listings fill it, never a turn of its kind under the
    source's credential."""
    return (
        src.access == OBSERVED_ACCESS
        and src.credential_mode == "shared"
        and not is_worker_source(src)
    )


def slack_mirrored(src: KnowledgeSource) -> bool:
    """Whether `src` is a Slack source whose private channels' copies live in the
    namespace's mirror, each read by the channel's current members."""
    return src.kind == "slack" and mirror_synced(src)


def linear_mirrored(src: KnowledgeSource) -> bool:
    """Whether `src` is a tracker source holding its own credential whose copies live in
    the namespace's mirror, each private team's read by the team's members."""
    return src.kind == "linear" and src.credential_mode == "shared" and mirror_synced(src)


def recording_mirrored(src: KnowledgeSource) -> bool:
    """Whether `src` is a recording source with a participants audience, whose meetings'
    copies live in the namespace's mirror, each read by its attendees."""
    return src.kind == "recording" and mirror_synced(src)


# The option that names who reads a kind's private containers' copies.
PRIVATE_OPTION = {"slack": "private_channels", "linear": "private_teams"}


def has_private_containers(kind: str) -> bool:
    """Whether a source of `kind` reads what its upstream shows the whole workspace and
    names its private containers in an option of its own (`private_access`)."""
    return kind in PRIVATE_OPTION


def private_access(kind: str, options: Mapping[str, Any]) -> str:
    """Who reads the copies of a Slack source's private channels or a tracker source's
    private teams, from its `private_channels` or `private_teams` option (`members` or
    `namespace`); '' for a source that reads none."""
    key = PRIVATE_OPTION.get(kind)
    private = options.get(key) if key else None
    return str(private.get("access") or "") if isinstance(private, Mapping) else ""


def private_slack(src: KnowledgeSource) -> bool:
    """Whether `src` is a Slack source that reads private channels, whoever reads their
    copies."""
    return src.kind == "slack" and bool(private_access(src.kind, src.kind_options))


def turn_mapped(src: KnowledgeSource) -> bool:
    """Whether `src`'s meeting and chat documents get turn maps, from its sync
    (`discussion_writes.write_item`) or, for the transcripts an older build wrote, from
    the turn backfill: a Zoom recording source's transcripts, a Drive source's Meet
    exports, a Slack source's threads and channel-days and a Notion source's meeting
    pages. A recording source of a removed provider keeps transcripts that never get
    one."""
    if src.kind == "recording":
        return src.config.get("provider") == "zoom"
    return src.kind in {"gdrive", "slack", "notion"}


# `AccessRule.reader_policy`: who reads the copies a source stores
# (docs/features/knowledge.md, Who reads a source's copies).
POLICY_COLLECTION_WIDE = "collection_wide"  # every reader of the namespace or collection
POLICY_SOURCE_PERMISSION_CHECKED = "source_permission_checked"  # a reader the provider admits
POLICY_OWNER_ONLY = "owner_only"  # the source's owner
# The owner, and each member who links their own account, through that account.
POLICY_CURRENT_TEAM_ACCESS = "current_team_access"
# A presenter whose own complete listing, within the source's bound, held the copy.
POLICY_PRESENTERS_LISTED = "presenters_listed"
POLICY_UNAVAILABLE = "unavailable"  # nobody, for `reason`
POLICY_NOT_STATED = "not_stated"  # the answer does not say; never "nobody"
# `AccessRule.reason`: the switch that stops every read of an `unavailable` source.
REASON_AUTH_OFF = "auth_off"
REASON_MIRRORED_SOURCES_OFF = "mirrored_sources_off"
REASON_WORKER_COPIES_OFF = "worker_copies_off"  # a copied worker source, copies off
REASON_WORKER_PAUSED = "worker_paused"  # a paused worker registration
# `AccessRule.limits`: the provider's shares the permission check does not follow.
LIMIT_GROUPS_NOT_EXPANDED = "groups_not_expanded"
LIMIT_SELECTED_GROUPS_ONLY = "selected_groups_only"
LIMIT_LINK_SHARES_NOT_READ = "link_shares_not_read"
# Of an observed source: its kind's listing under one person's account may not name every
# item they open, so an item leaves a presenter's list only once a lookup refuses it.
LIMIT_ENUMERATION_INCOMPLETE = "enumeration_incomplete"
# Of an observed source: an item only one presenter lists, or one the kind reports private
# to one person, is stored only once that presenter opts in.
LIMIT_SINGLE_PRESENTER_ITEMS_HELD = "single_presenter_items_held"

# The short label of each `reader_policy` a person reads on a source's card, in
# `loom knowledge source inspect` and in the dashboard's "Who reads" (`knowledgeSources.ts`
# POLICY_SHORT, which a unit test holds equal to this).
WHO_READS: Final[Mapping[str, str]] = MappingProxyType(
    {
        POLICY_COLLECTION_WIDE: "Collection-wide",
        POLICY_SOURCE_PERMISSION_CHECKED: "Per item",
        POLICY_OWNER_ONLY: "Own account",
        POLICY_CURRENT_TEAM_ACCESS: "Own account",
        POLICY_PRESENTERS_LISTED: "Observed",
        POLICY_UNAVAILABLE: "Nobody for now",
    }
)


@dataclass(frozen=True)
class AccessRule:
    """Who reads the copies a source stores, as `list`, `inspect` and `add` answer it."""

    reader_policy: str
    reason: str = ""
    # Whether the source's mode stores copies; None when the rule is not stated, or
    # does not claim the copy state (`worker_access_rule`).
    stores_copy: bool | None = None
    limits: tuple[str, ...] = ()
    # Of a `collection_wide` source a person acknowledged: when, and the readers counted
    # then; '' and None otherwise.
    acknowledged_at: str = ""
    reader_count: int | None = None


def collection_wide(src: KnowledgeSource) -> AccessRule:
    """The `collection_wide` rule of `src`, with its acknowledgement's time and reader
    count when a person acknowledged what it exposes."""
    ack = src.collection_wide_ack
    count = ack.get("reader_count")
    if not ack.get("at") or type(count) is not int:
        return AccessRule(POLICY_COLLECTION_WIDE, stores_copy=True)
    return AccessRule(
        POLICY_COLLECTION_WIDE, stores_copy=True, acknowledged_at=str(ack["at"]), reader_count=count
    )


def owner_only(src: KnowledgeSource) -> bool:
    """Whether only the source's owner reads its copies: a connected page-store source,
    whose turn reads no share list, so its documents are written with the owner alone."""
    return src.credential_mode == "connected" and src.kind == "notion"


def takes_later_matches(kind: str, items: list[dict[str, Any]]) -> bool:
    """Whether a later pass may bring in documents the items do not name now: false only
    when every item of a `gdrive` source is one `file`. A folder, drive, filter, page,
    database or project, and a recording source, list a set on each pass."""
    return not (kind == "gdrive" and items and all(i.get("type") == "file" for i in items))


def access_rule(
    src: KnowledgeSource, *, auth_on: bool, mirrors_on: bool, team_reads_on: bool, copies_on: bool
) -> AccessRule:
    """The rule of `src`, the first that matches. `auth_on`: the deployment requires
    sign-in; `mirrors_on`: it serves connected and crawl sources and a worker source's
    live reads; `team_reads_on` and `copies_on`: it serves a worker source's team reads
    and keeps its copies. An assigned source has one policy for each `access`: the
    namespace reads the copy it always keeps, or a mirrored one's copy is read through its
    upload's list. A source worker's registration states `worker_access_rule`. A
    worker row this build cannot read as one, and an `access` or mode this build does
    not write, state no rule, never `collection_wide`; a switch that stops every read
    answers `unavailable`."""
    if is_assigned(src):
        if src.access == NAMESPACE_ACCESS:
            return collection_wide(src)
        if not auth_on:
            return AccessRule(POLICY_UNAVAILABLE, REASON_AUTH_OFF, stores_copy=True)
        # Only a source's identity stream stores group memberships, and a stored row
        # admits its group's members while the stream is on and the row is within the
        # source's bound. The limit follows the option: whether the worker reads the
        # groups shows in the source's sync answer (`identities`).
        return AccessRule(
            POLICY_SOURCE_PERMISSION_CHECKED,
            stores_copy=True,
            limits=() if src.identity_stream else (LIMIT_GROUPS_NOT_EXPANDED,),
        )
    if is_worker_source(src):
        # That module imports this one.
        from server.knowledge.domain.mcp_worker_source import (
            WorkerSourceRefused,
            decode_worker_source,
            worker_access_rule,
        )

        try:
            config, _ = decode_worker_source(src)
        except WorkerSourceRefused:
            return AccessRule(POLICY_NOT_STATED)
        return worker_access_rule(
            config,
            auth_on=auth_on,
            mirrors_on=mirrors_on,
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        )
    if served(src):
        return collection_wide(src)
    if not mirror_synced(src):
        return AccessRule(POLICY_NOT_STATED)
    if not auth_on:
        return AccessRule(POLICY_UNAVAILABLE, REASON_AUTH_OFF, stores_copy=True)
    # The switch stops what reads under a person's or a registrant's authority. A shared
    # mirror's copies are read through their lists with it off (`source_access.prepare`).
    if src.credential_mode in ("connected", "crawl") and not mirrors_on:
        return AccessRule(POLICY_UNAVAILABLE, REASON_MIRRORED_SOURCES_OFF, stores_copy=True)
    if is_observed(src):
        # A presenter reads a copy under their own authority: none while the switch is off.
        if not mirrors_on:
            return AccessRule(POLICY_UNAVAILABLE, REASON_MIRRORED_SOURCES_OFF, stores_copy=True)
        return AccessRule(POLICY_PRESENTERS_LISTED, stores_copy=True, limits=observed_limits(src))
    if owner_only(src):
        return AccessRule(POLICY_OWNER_ONLY, stores_copy=True)
    if src.kind == "recording":
        # Each meeting's attendees read its copy in the mirror. The meeting store reports no
        # group membership: a group on a copy's list admits its members only through the
        # org identity source, once the source declares `group_evidence: org`.
        limits = (LIMIT_GROUPS_NOT_EXPANDED,) if src.config.get("audience_groups") else ()
        return AccessRule(POLICY_SOURCE_PERMISSION_CHECKED, stores_copy=True, limits=limits)
    if src.kind in ("linear", "slack"):
        return AccessRule(POLICY_SOURCE_PERMISSION_CHECKED, stores_copy=True)
    if src.kind == "gdrive":
        # Only a crawl reads group members, and only of the groups it selects.
        crawl = src.credential_mode == "crawl"
        groups = LIMIT_SELECTED_GROUPS_ONLY if crawl else LIMIT_GROUPS_NOT_EXPANDED
        return AccessRule(
            POLICY_SOURCE_PERMISSION_CHECKED,
            stores_copy=True,
            limits=(groups, LIMIT_LINK_SHARES_NOT_READ),
        )
    # A kind the sync gains states no rule until a row above names it.
    return AccessRule(POLICY_NOT_STATED)


def observed_limits(src: KnowledgeSource) -> tuple[str, ...]:
    """The limits of an observed source's `presenters_listed` rule: an item one presenter
    alone lists is held until they opt in, always, and, unless its kind's committed live
    verdict proves a person's listing names every item they open, an item leaves a list
    only once a lookup refuses it."""
    verdict = NATIVE_PERSON_LISTING.get(src.kind)
    complete = verdict is not None and verdict.enumeration_complete is True
    return (
        *(() if complete else (LIMIT_ENUMERATION_INCOMPLETE,)),
        LIMIT_SINGLE_PRESENTER_ITEMS_HELD,
    )


def id_list_config(src: KnowledgeSource) -> dict[str, Any] | None:
    """The config a build without items reads for `src`, or None when that build must
    not read it, so `src` is stored with `kind` empty: a source it cannot express, or
    one this build does not serve, whose documents that build would show to every
    reader. `list`, `inspect` and `update` answer the same `config`."""
    if not served(src):
        return None
    if src.kind == "recording":
        # A scope a build without it would read as an id list is stored with `kind` empty.
        return src.config if recording_scope.is_id_list(src.config) else None
    return config_from_items(src.kind, src.items, include_in(src.config))


def stale_walk_keys(src: KnowledgeSource, *, was: KnowledgeSource | None = None) -> tuple[str, ...]:
    """The sync-state keys `src` keeps none of: a recording source that lists meeting ids
    walks no windows, so the keys of a walk by scope it ran before go
    (`recording_scope.WALK_KEYS`), with the phase and window end a mirrored source's
    namespace row keeps of it (`recording_scope.WINDOW_KEYS`), and a page store source
    without a workspace item traverses nothing (`kinds.notion.WALK_KEYS`). When `was`, the
    source as it stood before, read its workspace, its `child_pages` go too: the
    traversal's map holds every page it knew, which a page turn would read as children of
    its own pages. A tracker source of team or workspace items records no containers, so
    the project entries a project source recorded go, with their earliest time a mirrored
    source's namespace row keeps: no turn moves them again. () for every other source."""
    if src.kind == "recording" and src.config.get("scope", "ids") == "ids":
        return (*recording_scope.WALK_KEYS, *recording_scope.WINDOW_KEYS)
    if reads_issues(src):
        return (source_containers.CONTAINERS, source_containers.SYNCED_THROUGH)
    if src.kind == "notion":
        # It imports this module.
        from server.knowledge.domain.kinds.notion import CHILD_PAGES, WALK_KEYS, reads_workspace

        if not reads_workspace(src.items):
            return (*WALK_KEYS, CHILD_PAGES) if was and reads_workspace(was.items) else WALK_KEYS
    return ()


def answered_config(src: KnowledgeSource) -> dict[str, Any]:
    """The `config` an op answers of `src`: a recording source's whole config, every other
    source's id-list config, else {}."""
    return src.config if src.kind == "recording" else (id_list_config(src) or {})


def stored_config(src: KnowledgeSource) -> dict[str, Any]:
    """What `config_json` holds: the id-list config, or the options alone."""
    config = id_list_config(src)
    return options_in(src.kind, src.config) if config is None else config


def json_object(raw: str) -> dict[str, Any]:
    """A stored JSON object (a source's config, a sync state), or {} when it is not one."""
    try:
        data = json.loads(raw or "{}")
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


# The sync state's mark of a source `knowledge.source.remove` retired: its id and when, as
# {"source_id": ..., "at": ISO time}, and "done_at" once the governance pass's link repair
# (`source_governance._retired_links`) left the source holding no item. Only a removal
# writes it, so the repair reaches no other retirement.
REMOVAL_MARK = "removal"


class RemovalMark(NamedTuple):
    """A removal's mark as a sync state holds it (`REMOVAL_MARK`)."""

    at: datetime
    done: bool  # the link repair left the source holding no item


def removal_mark(mark: object, source_id: str) -> RemovalMark | None:
    """The mark `mark`, a sync state's `REMOVAL_MARK` member, that `knowledge.source.remove`
    retired the source `source_id`; None when it names no removal, another source's, or
    a time it cannot read."""
    if not isinstance(mark, dict) or mark.get("source_id") != source_id:
        return None
    try:
        at = datetime.fromisoformat(str(mark.get("at")))
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    return RemovalMark(at, isinstance(mark.get("done_at"), str))


# The key of a source's stored options (`options_json`) that turns `discover_org_wide`
# on; written only as true, and only once every live process reads it
# (`access_list.DISCOVERABILITY_MIGRATION`).
DISCOVER_ORG_WIDE = "discover_org_wide"


def discovers_org_wide(options: Mapping[str, Any]) -> bool:
    """Whether a row's stored options (`json_object` of the column) turn
    `discover_org_wide` on: true alone does, so a row an older build rewrote, or one that
    does not read, hides what it would hide."""
    return options.get(DISCOVER_ORG_WIDE) is True


def with_option(options_json: str, key: str, value: Any) -> str:
    """Stored options with `key` set to `value`, or left out when `value` is empty or
    false, every other key kept as stored, as canonical JSON."""
    options = json_object(options_json)
    if value:
        options[key] = value
    else:
        options.pop(key, None)
    return json.dumps(options, sort_keys=True, separators=(",", ":"))


# The key of a source's stored options that holds its `reads_as` mapping, written only
# when it maps a label. A build that does not know it reads the source as mapping nothing,
# and its rewrite of a native row drops it: either way no bot reads more.
READS_AS = "reads_as"
READS_AS_MAX_PRINCIPALS = 32  # not a setting: the update op's wire contract, per label
READS_AS_MAX_CHARS = 256  # not a setting: the update op's wire contract, per principal
# What a mapping names: a user by the email a source's lists name, or one of its groups.
_USER, _GROUP = "user:", "group:"


def parse_reads_as(value: Mapping[str, Sequence[str]]) -> dict[str, tuple[str, ...]]:
    """`{label: (principal, ...)}`: each label a bot identity label
    (`principals.READS_AS_LABEL`), mapped to 1 to READS_AS_MAX_PRINCIPALS principals, each
    `user:<email>` or `group:<name>` of at most READS_AS_MAX_CHARS characters, lower-cased
    and trimmed as `access_list._names` keeps a list's entries. Labels and principals come
    back distinct and sorted; {} maps nothing. BadConfigError names the first label or
    principal it refuses."""
    if not isinstance(value, Mapping):
        raise BadConfigError("reads_as: an object of identity labels, each to its principals")
    if len(value) > READS_AS_MAX_LABELS:
        raise BadConfigError(f"reads_as: at most {READS_AS_MAX_LABELS} labels")
    mapping: dict[str, tuple[str, ...]] = {}
    for label, named in value.items():
        if not isinstance(label, str) or not READS_AS_LABEL.fullmatch(label):
            raise BadConfigError(f"reads_as: label {shown(label)}: {READS_AS_LABEL_RULE}")
        if (
            isinstance(named, str)
            or not isinstance(named, Sequence)
            or not 1 <= len(named) <= READS_AS_MAX_PRINCIPALS
        ):
            raise BadConfigError(
                f"reads_as: label {label!r} maps 1 to {READS_AS_MAX_PRINCIPALS} principals"
            )
        mapping[label] = tuple(sorted({_reads_as_principal(label, p) for p in named}))
    return dict(sorted(mapping.items()))


def _reads_as_principal(label: str, value: object) -> str:
    principal = value.strip().lower() if isinstance(value, str) else ""
    name = principal.partition(":")[2]
    if (
        len(principal) > READS_AS_MAX_CHARS
        or not principal.startswith((_USER, _GROUP))
        or not name
        or (principal.startswith(_USER) and "@" not in name)
        or any(c.isspace() or not c.isprintable() for c in name)
    ):
        raise BadConfigError(
            f"reads_as: label {label!r}: principal {shown(value)} is user:<email> or "
            f"group:<name>, at most {READS_AS_MAX_CHARS} characters"
        )
    return principal


def user_of(principal: str) -> str:
    """The email a mapping's `user:<email>` principal names; '' for a group."""
    return principal.removeprefix(_USER) if principal.startswith(_USER) else ""


def group_of(principal: str) -> str:
    """The group a mapping's `group:<name>` principal names; '' for a user."""
    return principal.removeprefix(_GROUP) if principal.startswith(_GROUP) else ""


def mapped_users(mapping: Mapping[Any, Iterable[str]]) -> frozenset[str]:
    """The emails the `user:` principals of `mapping` name, over all its keys."""
    return frozenset(e for named in mapping.values() for p in named if (e := user_of(p)))


def mapped_groups(mapping: Mapping[Any, Iterable[str]]) -> frozenset[str]:
    """The groups the `group:` principals of `mapping` name, over all its keys."""
    return frozenset(g for named in mapping.values() for p in named if (g := group_of(p)))


def reads_as_added(
    mapping: Mapping[str, Sequence[str]], held: Mapping[str, Sequence[str]]
) -> dict[str, tuple[str, ...]]:
    """The principals `mapping` maps each label to that `held` does not: what storing it
    widens. {} for a mapping that only keeps or removes principals."""
    added = {
        label: tuple(p for p in named if p not in held.get(label, ()))
        for label, named in mapping.items()
    }
    return {label: named for label, named in added.items() if named}


def stored_reads_as(options: Mapping[str, Any]) -> dict[str, tuple[str, ...]] | None:
    """The `reads_as` mapping a row's stored options hold (`json_object` of the column),
    {} for none; None when the stored value does not parse, which a reader takes as
    mapping nothing."""
    stored = options.get(READS_AS)
    if stored is None:
        return {}
    try:
        return parse_reads_as(stored)
    except BadConfigError:
        return None


class MappedSource(NamedTuple):
    """An active source whose stored `reads_as` names a label: where it is, its id, the
    labels its mapping names, and its mapping as a reader takes it (`stored_reads_as`), {}
    for one that does not read and for a row read without its principals."""

    namespace: str
    name: str
    source_id: str
    labels: tuple[str, ...]
    reads_as: dict[str, tuple[str, ...]]


# The key of a source's stored options that holds its recheck age, in whole seconds;
# written only when set, and only once every live process reads it
# (RECHECK_AGE_MIGRATION).
RECHECK_AFTER_S = "recheck_after_s"


def recheck_after(options: Mapping[str, Any]) -> int:
    """A row's stored recheck age, from its parsed options: a positive whole number of
    seconds, else 0 (off)."""
    value = options.get(RECHECK_AFTER_S)
    return value if type(value) is int and value > 0 else 0


# The keys of a native source's stored options that hold its upstream tenant
# (`KnowledgeSource.tenant_key`) and the reason it is kept beside another registration of
# that tenant (`KnowledgeSource.duplicate_reason`), each written only when set. An older
# build's rewrite of the row drops both: the tenant is asked again after the source's next
# turn that ends ok, and a dropped reason is gone until it is recorded again.
TENANT_KEY = "tenant_key"
DUPLICATE_REASON = "duplicate_reason"
DUPLICATE_REASON_CHARS = 200  # not a setting: a stored reason is a sentence, not a document
# How a registration of a source's upstream in a namespace the caller does not read is
# named, in the warning of an add and in inspect's overlaps.
HIDDEN_REGISTRATION = "another registration (an org admin can see where)"


def hidden_words(n: int) -> str:
    """How `n` registrations in namespaces the caller does not read are named."""
    if n == 1:
        return HIDDEN_REGISTRATION
    return f"{n} other registrations (an org admin can see where)"


# The keys of a source's stored options that hold its collection-wide acknowledgement
# (`KnowledgeSource.collection_wide_ack`), its upstream rights declaration
# (`KnowledgeSource.upstream_rights`) and the deadline from which it is withheld while it
# lacks either (`KnowledgeSource.ack_due_at`), each written only when set. They are written before
# every live process keeps them too (`exposure.COLLECTION_WIDE_ACK_MIGRATION`): until
# then an add or an assignment that lacks an acknowledgement is stored due rather than
# refused, and one a person acknowledges over HTTP stores it.
COLLECTION_WIDE_ACK = "collection_wide_ack"
UPSTREAM_RIGHTS = "upstream_rights"
ACK_DUE_AT = "ack_due_at"


def object_option(options: Mapping[str, Any], key: str) -> dict[str, Any]:
    """A row's stored object option `key`, from its parsed options: {} when absent or not
    an object."""
    value = options.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def text_option(options: Mapping[str, Any], key: str) -> str:
    """A row's stored text option `key`, from its parsed options: '' when absent or not
    text."""
    value = options.get(key)
    return value if isinstance(value, str) else ""


# The key of a native source's stored options that pauses its sync; written only as true,
# and only once every live process honours it (SOURCE_PAUSE_MIGRATION).
PAUSED = "paused"
# A row's stored options as a read's coverage reduces them, when they pause the source:
# its pause alone, the form `paused_option` reads.
PAUSED_ONLY = json.dumps({PAUSED: True}, separators=(",", ":"))


def paused_option(options: Mapping[str, Any]) -> bool:
    """Whether a native row's stored options pause its sync: true alone does, so options
    that do not read pause nothing."""
    return options.get(PAUSED) is True


# The key of a native source's stored options that records when an admin turned mining on
# for it while it was rolling (`KnowledgeSource.mining_enabled_at`); written only when set,
# and only once every live process runs ROLLING_MINING_MIGRATION.
MINING_ENABLED_AT = "mining_enabled_at"


def mining_enabled_option(options: Mapping[str, Any]) -> str:
    """A native row's stored `MINING_ENABLED_AT`: an ISO time, else ''."""
    value = options.get(MINING_ENABLED_AT)
    return value if isinstance(value, str) else ""


def takes_recheck(src: KnowledgeSource) -> bool:
    """Whether `src` takes a recheck age: a source the sync writes into its namespace's
    mirror, whose copies are read per item (`mirror_synced`), through a shared or
    connected credential, the two a live re-read reads with. A crawl's copies are never
    re-read live, and a worker's are judged by their own list's bound instead."""
    return mirror_synced(src) and src.credential_mode in {"shared", "connected"}


# The keys of a source's stored options (`options_json`) that turn its identity stream on
# and name the entity kind its users are recorded as; each written only when not the
# default.
IDENTITY_STREAM = "identity_stream"
IDENTITY_KIND = "identity_kind"
IDENTITY_KIND_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")


def identity_options(options: Mapping[str, Any]) -> tuple[bool, str]:
    """(`identity_stream`, `identity_kind`) as a row's stored options (`json_object` of the
    column) set them: the stream is on only for true, and a kind that is no kind's name
    reads as the default."""
    kind = options.get(IDENTITY_KIND)
    if not isinstance(kind, str) or IDENTITY_KIND_PATTERN.fullmatch(kind) is None:
        kind = DEFAULT_IDENTITY_KIND
    return options.get(IDENTITY_STREAM) is True, kind


# The key of an assigned source's stored options that designates it its org's identity
# source, written only as true, and the key of every source's group evidence
# (`GroupEvidence.stored`).
ORG_IDENTITY = "org_identity"
GROUP_EVIDENCE = "group_evidence"


def org_identity_option(options: Mapping[str, Any]) -> bool:
    """Whether a row's stored options (`json_object` of the column) designate it its org's
    identity source: true alone."""
    return options.get(ORG_IDENTITY) is True


def group_evidence_option(options: Mapping[str, Any]) -> GroupEvidence:
    """A row's group evidence as its stored options (`json_object` of the column) set it.
    Only `org` with a boolean or no `authoritative_directory` reads as the org's: anything
    else, a later build's value included, reads as the source's own, which admits no member
    the source did not send."""
    return _evidence(options.get(GROUP_EVIDENCE))


def group_evidence_value(raw: str) -> GroupEvidence:
    """`group_evidence_option` of the stored value alone, as JSON text: '' for none."""
    try:
        return _evidence(json.loads(raw) if raw else None)
    except ValueError:
        return GroupEvidence()


def _evidence(stored: object) -> GroupEvidence:
    if not isinstance(stored, dict) or stored.get("mode") != EVIDENCE_ORG:
        return GroupEvidence()
    authoritative = stored.get("authoritative_directory", False)
    if not isinstance(authoritative, bool):
        return GroupEvidence()
    return GroupEvidence(EVIDENCE_ORG, authoritative)


# Which bound cut a source's last turn short; '' means the turn ran to its end. A closed
# set: nothing else is written or answered.
CUT_DOCUMENTS = "documents"  # the turn's document bound (the pass's if mirrored) was spent
CUT_TIME = "time"  # the pass's time budget was spent
CUT_RATE_LIMITED = "rate_limited"  # the source limited the requests
# The source's own reader stopped before the end of its listing: a listing the store
# could not search whole, an item that listed nothing, a result the store cut.
CUT_READER_BOUND = "reader_bound"
# An assigned source's worker ran out of time while it checked which copies a full
# listing that completed no longer names.
CUT_ABSENCE_CHECK = "absence_check"
CUT_REASONS = (CUT_DOCUMENTS, CUT_TIME, CUT_RATE_LIMITED, CUT_READER_BOUND, CUT_ABSENCE_CHECK)

# A turn's status when the upstream budget store did not answer: nothing more was sent,
# no item is charged a pass for it, and the next pass tries again.
BUDGET_UNAVAILABLE = "upstream_budget_unavailable"
# A turn's status while the deployment's sealing root is not available (its key manager has
# not answered): the stored credential may be under it, so nothing was read or sent, and the
# next pass tries again.
CREDENTIAL_UNAVAILABLE = "credential_unavailable"
SEALING_UNAVAILABLE = (
    "the sealing root is not available; the source resumes when the key manager answers"
)
# The statuses of a last turn that did not fail, in both modes: `provider_removed` ends
# only a meet recording source's turn, which the sync does not count as failed, and
# `upstream_budget_unavailable` a turn that sent nothing while the budget store did not
# answer, which the next pass tries again; `dependency_hold` a turn a dependency outage
# stopped, which charged no item and tries again once the hold ends.
PASSED_STATUSES = ("", "ok", "provider_removed", BUDGET_UNAVAILABLE, "dependency_hold")
# A turn's status when the upstream answered that its admin turned the API off: no turn
# runs until an admin updates the source or asks for a sync, or a check or probe of the
# API the turns call passes (`clear_disabled`). The state's `disabled` names the reason
# and what an admin does.
UPSTREAM_DISABLED = "upstream_disabled"
# What an admin does about it, when the upstream's mapping names nothing else. A sync
# request releases a source of every credential mode; a check releases only one whose
# probe reads the API the turns call.
DISABLED_ACTION = (
    "Ask an admin of the upstream account to turn the API back on, then sync the source now."
)
# The sync-state key holding when a turn last ended ok, which dates a source's freshness:
# every turn stamps `last_synced_at`, a failed one too.
LAST_OK_AT = "last_ok_at"

# The files of one source whose write a required regression suite holds are recorded
# in its sync state up to this many; past it a held file is counted and not recorded.
CHECKS_HELD_RECORDED = 500  # not a setting: it bounds one source's stored sync state
# The held files a source's status lists, by address; `checks_held_total` counts all.
CHECKS_HELD_SHOWN = 20  # not a setting: a wire bound the status's readers rely on

# The parts of a stored sync state a reader sees, with their types. The rest (`full`,
# `full_listed_at`, `file_waits`, `waits_reset_for`, `retry_granted_for`,
# `retry_classes`, `retry_for`, `request_idle_at`, `push_delivered_at`, `cut_at`,
# `LAST_OK_AT`, and a page store's `child_pages`, `data_sources`, `changes` and `queue`)
# is the worker's own bookkeeping, a removed source's `removal` the governance pass's
# (`REMOVAL_MARK`), and an assigned source's `rate_budget` its admin's declared rate, which
# inspect answers to an admin. `checks_held` and `checks_held_total` are derived from the
# stored record of held files, and a page store's `traversal` from its traversal's state
# (`sync_of`), and `containers` and `containers_total` from the stored container entries
# (`sync_shown`).
SYNC_FIELDS: dict[str, type] = {
    "requested_at": str,
    "last_synced_at": str,
    "status": str,
    "documents_seen": int,
    "changed": int,
    "removed": int,
    "unconverted": int,
    "unconverted_reasons": dict,
    "skipped": int,
    "error": str,
    "cut_reason": str,
    "pending_extract": int,
    "last_extracted_at": str,
    "extracted": int,
    "flagged_pinned": int,
    "unextracted": int,
    "extract_error": str,
    "checks_held": list,
    "checks_held_total": int,
    # A rate-limited turn's: when the source's upstream budget lets the next request out.
    "paused_until": str,
    # A Slack source's: up to when its follow-the-store legs reflect Slack's changes.
    "slack_changes_reflected_at": str,
    "slack_reply_edits_reflected_at": str,
    "slack_old_reply_edits_reflected_at": str,
    # A Slack source's: since when every turn found its token revoked; '' while it is not.
    "revoked_since": str,
    # The files given up for their size, until each changes; and a Drive source's files
    # the last turn wrote with their comments cut at the bound, or without them unread.
    "too_large": int,
    "comments_cut": int,
    "comments_unread": int,
    # A mirrored source's: the embedded parts with their own access, such as comments
    # some readers of their file cannot open, the last turn's writes left out.
    "parts_left_out": int,
    # A page store's: the blocks the pages the last turn wrote left out, by type.
    "skipped_blocks": dict,
    # What the secret screen did over the last turn's writes.
    "secrets_masked": int,
    "secrets_held": int,
    "documents_refused": int,
    # A Slack source's: the threads the last turn left out under its bot thread rule, and
    # those its memory of left-out threads dropped past its bound.
    "bot_threads_left_out": int,
    "bot_threads_forgotten": int,
    # The dependency a held turn waits for, shown while the status names it
    # (`dependency_hold_of`). The failed items by class are counted when read (`sync_of`).
    "dependency_hold": dict,
    # The links the last turn's writes stored, tombstoned, refused for an attribute or an
    # address, cut at the per-item cap, and refused by the relation registry by reason.
    "links_written": int,
    "links_retracted": int,
    "links_invalid": int,
    "links_capped": int,
    "links_refused": dict,
    # The facet rows the last turn's writes stored, the facet values its rules dropped,
    # and each facet rule's counts.
    "facets_written": int,
    "facets_dropped": int,
    "facet_rules": dict,
    # A rolling source's: the copies derived again since it began rolling, and the media
    # copies handed to transcription again, whose jobs write them later; when its window
    # began to apply ('' while it is not rolling); the age of its oldest live copy and the
    # copies the governance pass removed at their window's end, none derived again.
    "rederived_total": int,
    "rederive_queued": int,
    "rolling_since": str,
    "max_derived_age_s": int,
    "purged_unrederived": int,
    # A recording source read by scope's walk: the days and users its current listing
    # covers and has listed, when it last listed a user's window to its end, the windows
    # a turn walked again for an expired page token, and the users the store does not
    # know. The cursor itself (`window_cursor`, answered as `window_phase` and
    # `window_end`), `users_gone` and `config_sha256` are the worker's; a mirrored
    # source's namespace row keeps `window_phase` and `window_end` themselves, its cursor
    # staying in the mirror.
    "window_phase": str,
    "window_end": str,
    "days_listed": int,
    "days_total": int,
    "users_walked": int,
    "users_total": int,
    "window_advanced_at": str,
    "page_token_expired": int,
    "users_not_found": int,
    # A recording source's last turn: the summaries it wrote, found gone at the store and
    # withheld (a person the opt-out list or a speaker erasure holds, or a list or map it
    # could not read), and the meetings it found with no transcript, waiting or given up.
    "summaries_written": int,
    "summary_gone": int,
    "summary_withheld": int,
    "no_transcript": int,
    # A recording source that follows the store: the meetings the store listed in its
    # trash or answered deleted whose copies its turns recorded for removal since the last
    # full listing began (the state's `store_deleted_in` names that listing).
    "store_deleted": int,
    # A recording or Drive source's media items handed to transcription and not yet
    # written as copies; and a mirrored source's, without counts, which of
    # `pending_transcription`, `no_extractor` and `transcription_failed:<code>` its last
    # turn saw, since a mirror's figures stay in it.
    "pending_transcription": int,
    "transcription_codes": list,
    # With `UPSTREAM_DISABLED`: {reason, action, at}; and the last probe's record: a
    # passing check that released the source from `UPSTREAM_DISABLED`, or a scheduled
    # probe while it failed (`source_probe_state`).
    "disabled": dict,
    "probe": dict,
    # The last machine blocks the last turn's derives ignored, each {address, block,
    # reason}.
    "block_issues": list,
    # When a full listing last and first completed; a mirrored source's namespace row
    # copies both from its mirror row.
    "last_full_at": str,
    FIRST_FULL_KEY: str,
    # The links the last turn's writes quoted or skipped, by outcome; absent when they
    # unfurled none.
    "unfurl": dict,
}


def disabled_error(reason: str) -> str:
    """The error a sync state records, and every answer repeats, for an upstream that
    answered with the reason code `reason` that its API is turned off."""
    return f"the upstream API is turned off ({reason})"


def clear_disabled(detail: dict[str, Any]) -> bool:
    """Leave `UPSTREAM_DISABLED` in the sync state `detail`: `disabled` popped and
    `status` and `error` set to '', so no surface keeps the disabled words and the next
    turn writes the real status. True when the status was `UPSTREAM_DISABLED`; False,
    changing nothing, for any other."""
    if detail.get("status") != UPSTREAM_DISABLED:
        return False
    detail.pop("disabled", None)
    detail["status"] = detail["error"] = ""
    return True


_BLOCK_ISSUE_KEYS: Final = ("address", "block", "reason")


def meeting_id_of(metadata: Mapping[str, Any], title: str) -> str:
    """A stored recording transcript's meeting id: `metadata["source_meeting_id"]` when it
    is a string `recording_scope.ID_RE["zoom"]` accepts, else the id in a listing title
    (`LISTING_TITLE_RE`), else ''. A title a speaker erasure rewrote names none."""
    stated = metadata.get("source_meeting_id")
    if isinstance(stated, str) and recording_scope.ID_RE["zoom"].fullmatch(stated):
        return stated
    found = LISTING_TITLE_RE.match(title or "")
    return found.group(1) if found else ""


def sync_of(detail: str) -> dict[str, Any]:
    """The parts of a stored sync state a reader sees, each of its type; {} before
    any request or pass. The cut reason is the last turn's alone: a turn that stamps
    `last_synced_at` and leaves `cut_at` (a build without the field wrote it) shows none,
    and neither does a stored word outside `CUT_REASONS`. The probe is shown as
    `source_probe_state.record_of` reads it, its failures as they stand
    (`source_probe_state.standing`): none for a record it cannot read, and an unknown
    reason as ''. The files a required regression suite holds are listed by address, at
    most `CHECKS_HELD_SHOWN`, each with the hash results are recorded under;
    `checks_held_total` counts every one, the ones past the record's bound included."""
    return sync_of_state(json_object(detail))


def sync_of_state(state: dict[str, Any]) -> dict[str, Any]:
    """`sync_of` of a stored sync state already decoded. The failed items by class are
    counted from the waits it keeps (`failures.failed_counts`), so a build that rewrites
    the waits and knows no counts never leaves stale ones beside them."""
    shown = {k: v for k, t in SYNC_FIELDS.items() if isinstance(v := state.get(k), t)}
    if dependency_hold_of(state) is None:
        shown.pop("dependency_hold", None)
    if isinstance(stated := shown.pop("unfurl", None), dict):  # outcome -> links, each a count
        if counts := {str(k): v for k, v in stated.items() if type(v) is int and v > 0}:
            shown["unfurl"] = counts
    if isinstance(waits := state.get("file_waits"), dict):
        shown["failed_counts"] = failures.failed_counts(waits)
    shown.update(recording_scope.window_shown(state.get("window_cursor")))
    cut_at = state.get("cut_at")
    of_last_turn = isinstance(cut_at, str) and cut_at == state.get("last_synced_at")
    if not of_last_turn or shown.get("cut_reason") not in CUT_REASONS:
        shown.pop("cut_reason", None)
    shown.update(checks_held_shown(state))
    if repositories := repositories_shown(state):
        shown["repositories"] = repositories
    from server.knowledge.domain.kinds.notion import traversal_shown  # it imports this module

    if (traversal := traversal_shown(state)) is not None:
        shown["traversal"] = traversal
    if isinstance(issues := shown.get("block_issues"), list):
        shown["block_issues"] = [
            {k: i[k] for k in _BLOCK_ISSUE_KEYS}
            for i in issues
            if isinstance(i, dict) and all(isinstance(i.get(k), str) for k in _BLOCK_ISSUE_KEYS)
        ]
    if (reason := blocked_reason(state)) is not None:
        shown["status"], shown["reason"] = "blocked", reason
    shown.pop("disabled", None)
    if shown.get("status") == UPSTREAM_DISABLED and (off := disabled_record(state)) is not None:
        shown["disabled"] = off
    # A malformed probe record reads as none (`source_probe_state.record_of`), and a turn
    # that ended ok since it ends its failures in a row, as the next probe counts them.
    probed = source_probe_state.standing(
        source_probe_state.record_of(shown.pop("probe", None)), state.get(LAST_OK_AT)
    )
    if probed is not None:
        shown["probe"] = source_probe_state.as_detail(probed)
    return shown


def dependency_hold_of(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The dependency hold a sync state records, while its status names it: a build that
    knows no hold rewrites the status and leaves the key, which then holds nothing, and so
    does a hold a turn set after a turn-wide status ended it (a rate limit, a refused
    credential: `TurnResult.set_dependency_hold`)."""
    held = state.get("dependency_hold")
    if not isinstance(held, dict) or state.get("status") != "dependency_hold":
        return None
    return held


def disabled_record(state: Mapping[str, Any]) -> dict[str, str] | None:
    """A sync state's `disabled` record as every surface shows it: its reason, action and
    time as text within their bounds; None when it holds none."""
    off = state.get("disabled")
    if not isinstance(off, dict):
        return None
    return {
        "reason": str(off.get("reason") or "")[:64],
        "action": str(off.get("action") or "")[:200],
        "at": str(off.get("at") or ""),
    }


# A github repository's status in its source's sync state: read, not readable (a refusal,
# a private repository with no attestation, a rename), paused by a rate limit, or left out
# of the installation (its issues are retired after the second complete list that lacks it).
REPOSITORY_STATUSES = ("ok", "no_access", "rate_limited", "withdrawn_pending")
# A repository's `pulls_status` and `ids_status` (`source_sync_github`): one of
# BACKFILL_STATUSES while the full listing that names its every item again is due or under
# way, `deferred` once a rate limit cut it short.
BACKFILL_STATUSES = ("backfilling", "deferred")
IDS_STATUSES = ("ok", *BACKFILL_STATUSES)
PULLS_STATUSES = (*IDS_STATUSES, "missing_permission")


def repositories_shown(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A github source's repositories as its sync block serves them, by name: each one's
    status and why, since when a page of its listing has been stuck and at which size
    while that is why it is `no_access` (the `stuck` record names the reason it set), when
    a rate limit lets its reads go on, when its last listing that reached its end started,
    the stamp its next listing starts from, its stored copies and pull requests among
    them, and how its pull requests' and its node ids' backfills stand. Ids, times and
    counts only; [] for any other source."""
    found = state.get("github_repositories")
    if not isinstance(found, Mapping):
        return []

    def text(entry: Mapping[str, Any], key: str) -> str:
        value = entry.get(key)
        return value if isinstance(value, str) else ""

    def count(entry: Mapping[str, Any], key: str) -> int:
        value = entry.get(key)
        return value if type(value) is int else 0

    out = []
    for name, entry in sorted(found.items()):
        if not isinstance(entry, Mapping):
            continue
        status, reason = text(entry, "status"), text(entry, "status_reason")
        stuck = entry.get("stuck")
        if not (
            isinstance(stuck, Mapping) and status == "no_access" and stuck.get("reason") == reason
        ):
            stuck = {}  # none, or one an older build kept past a status it set otherwise
        pulls, ids = text(entry, "pulls_status"), text(entry, "ids_status")
        backfilling = pulls in BACKFILL_STATUSES or ids in BACKFILL_STATUSES
        out.append(
            {
                "repository": name,
                "status": status if status in REPOSITORY_STATUSES else "",
                "reason": reason,
                "stuck_since": text(stuck, "at"),
                "stuck_size": count(stuck, "size"),
                "reset_at": text(entry, "reset_at"),
                "last_synced_at": text(entry, "listed_at"),
                "stamp": text(entry, "stamp"),
                "documents": count(entry, "documents"),
                "pulls_status": pulls if pulls in PULLS_STATUSES else "",
                "pull_documents": count(entry, "pull_documents"),
                "ids_status": ids if ids in IDS_STATUSES else "",
                "backfill_stamp": text(entry, "full_since") if backfilling else "",
            }
        )
    return out


def blocked_reason(state: dict[str, Any]) -> str | None:
    """The first reason governance blocks the source of the sync state `state`, None when
    nothing blocks it. Governed state Loom could not read blocks the source whatever its
    last turn did: governance can block a source whose sync is off."""
    blocked = state.get("blocked")
    if not isinstance(blocked, list):
        return None
    return next((r for r in blocked if isinstance(r, str)), None)


def shown_status(state: dict[str, Any]) -> str:
    """The status `sync_of_state` shows for `state`, read alone: `blocked` while governance
    blocks the source, else its stored status, '' with none."""
    if blocked_reason(state) is not None:
        return "blocked"
    status = state.get("status")
    return status if isinstance(status, str) else ""


def checks_held_shown(state: dict[str, Any]) -> dict[str, Any]:
    """`checks_held` and `checks_held_total` as a source's status serves them, from its
    sync state: the first CHECKS_HELD_SHOWN recorded entries by address, each in the
    fields of the refusal's entry, and how many the source holds. {} when it holds
    none."""
    records, total = checks_held_in(state)
    if not total:
        return {}
    records.sort(key=lambda r: str(r.get("source_uri") or ""))
    return {
        "checks_held": [_held_entry(r) for r in records[:CHECKS_HELD_SHOWN]],
        "checks_held_total": total,
    }


def checks_held_in(state: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """A sync state's records of the files a required regression suite holds, and how
    many it holds: the recorded ones and those past the record's bound."""
    held = state.get("checks_held")
    records = [r for r in held.values() if isinstance(r, dict)] if isinstance(held, dict) else []
    over = state.get("checks_held_over")
    return records, len(records) + (over if isinstance(over, int) else 0)


def _held_entry(record: dict[str, Any]) -> dict[str, Any]:
    """One recorded held file as a source's status serves it: the fields of the
    refusal's entry for the address."""
    return {
        "source_uri": str(record.get("source_uri") or ""),
        "suite": str(record.get("suite") or ""),
        "revision": int(record.get("suite_revision") or 0),
        "state": str(record.get("state") or ""),
        "passed": int(record.get("passed") or 0),
        "failed": int(record.get("failed") or 0),
        "unavailable": int(record.get("unavailable") or 0),
        "drifted": int(record.get("drifted") or 0),
        "content_sha256": str(record.get("content_sha256") or ""),
    }


def prompt_not_before(detail: dict[str, Any], *, gap_s: float, hold_s: float) -> datetime | None:
    """The earliest time the request worker may start a turn on a source with the sync
    state `detail`: `gap_s` after its last turn finished, so a source gets one turn per
    gap however often it is asked for, and `hold_s` after a turn that served a request
    found nothing to write (`request_idle_at`), so requests that concern none of the
    source's documents start one turn per hold. None for a source no turn has finished
    on, which may start at once."""
    waits = (("last_synced_at", gap_s), ("request_idle_at", hold_s))
    times = [
        at + timedelta(seconds=wait_s)
        for key, wait_s in waits
        if (at := _aware(detail.get(key))) is not None
    ]
    return max(times, default=None)


def _aware(stored: Any) -> datetime | None:
    """A stored ISO time with its offset, or None when it is not one."""
    try:
        at = datetime.fromisoformat(str(stored or ""))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def full_request_waits(
    detail: Mapping[str, Any], cursor: recording_scope.WindowCursor | None
) -> bool:
    """Whether the sync state `detail` of a source of any kind holds a full sync request
    that no full listing has taken; `cursor` is its `window_cursor` decoded. A recording
    walk by scope takes every request made before it began, also when its last turn ends
    short and leaves that request recorded, so a request waits only when it was made after
    the running walk began, or after the last one began when none runs. A source that
    walks no windows holds a waiting request until a turn serves it."""
    asked = detail.get("requested_at")
    if not (detail.get("full") and asked):
        return False
    began = (
        cursor.started_at
        if cursor is not None and cursor.phase == "full"
        else _aware(detail.get("full_walked_from"))
    )
    at = _aware(asked)
    return began is None or (at is not None and at > began)


# What a namespace's readers see of a mirrored source's sync: never its counts, its
# reasons or its error text, which describe what the mirror holds. Its upstream hold, a
# dependency and its times, describes none of it, nor do the times a full listing last
# and first completed or its token was first refused, and nor does a recording source's
# walk progress: days, users counted and times, never a user or a meeting.
_MIRRORED_SYNC_SHOWN = frozenset(
    {
        "requested_at",
        "last_synced_at",
        "status",
        "dependency_hold",
        "transcription_codes",
        *recording_scope.SHOWN_KEYS,
        "last_full_at",
        FIRST_FULL_KEY,
        "revoked_since",
    }
)
# What a source's sync state records about documents waiting to be mined. With mining off
# none waits, so the stored values describe nothing.
_WAITING_TO_BE_MINED = frozenset({"pending_extract", "extract_error"})


def revoked_purge_at(since: Any, days: int) -> datetime | None:
    """When the copies of a source whose token stays revoked are deleted for good: `days`
    after `since`, the first refusal of the run (`revoked_since`); None without one."""
    at = _aware(since)
    return at + timedelta(days=days) if at is not None else None


# The status of a source whose token its upstream has refused as revoked for a day
# (`source_revocation.status_of`); before that, the refusal reads `credential_invalid`.
CREDENTIAL_REVOKED = "credential_revoked"
# The sync-state keys of one run of a source's revoked-token refusals: when it began and
# when its purge's receipt was written, cleared together.
REVOKED_CLOCK_KEYS = ("revoked_since", "revoked_purged_at")


def revoked_clock_cleared(detail: Mapping[str, Any]) -> dict[str, str]:
    """The keys that stop the revoked-token clock in the sync state `detail`, {} when no
    key of it is set."""
    if any(detail.get(k) for k in REVOKED_CLOCK_KEYS):
        return dict.fromkeys(REVOKED_CLOCK_KEYS, "")
    return {}


def sync_shown(src: KnowledgeSource, detail: str) -> dict[str, Any]:
    """The sync state the namespace's readers are shown for `src` (`sync_of`), with when a
    revoked token's copies are deleted for good (`revoked_purge_at`), derived from the
    setting as it is now and never stored, and the source's containers, failing and behind
    first, at most `source_containers.CONTAINERS_SHOWN_MAX`, with `containers_total`
    counting every one, and `revalidated` once a revalidation pass has run
    (`revalidation.shown`): none of them for a mirrored source."""
    return sync_shown_state(src, json_object(detail))


def sync_shown_state(src: KnowledgeSource, state: dict[str, Any]) -> dict[str, Any]:
    """`sync_shown` of a stored sync state already decoded."""
    shown = sync_of_state(state)
    shown.update(source_containers.shown(state.get(source_containers.CONTAINERS)))
    if (revalidated := revalidation.shown(state.get(revalidation.STATE_KEY))) is not None:
        shown["revalidated"] = revalidated
    if not served(src):
        return {k: v for k, v in shown.items() if k in _MIRRORED_SYNC_SHOWN}
    days = settings.knowledge_source_revoked_purge_days
    # A chat source's purge waits out the days; a rolling source's is queued at once.
    due = revoked_purge_at(shown.get("revoked_since"), days) if src.kind == "slack" else None
    if due is not None:
        shown["revoked_purge_at"] = due.isoformat()
    from server.knowledge.domain import mining  # mining imports this module

    if not mining.served_mines(src):
        return {k: v for k, v in shown.items() if k not in _WAITING_TO_BE_MINED}
    return shown


# The key of a narrowed source's sync state under which the runs of its owed split note the
# collection's decisions they left `unrecorded`, each waiting on a row of the mirror that no
# record states: the switch they ran under and the keys, at most UNRECORDED_KEYS_MAX in key
# order (`source_retirements._note_unrecorded`), which `knowledge.source.inspect` shows the
# namespace's admins. No reader's sync block shows it (`SYNC_FIELDS`).
SPLIT_UNRECORDED = "decisions_split_unrecorded"
UNRECORDED_KEYS_MAX = 50


def unrecorded_keys(detail: Mapping[str, Any], switch: str) -> list[str]:
    """The decision keys the note in the sync state detail `detail` names
    (`SPLIT_UNRECORDED`) for the switch queued at `switch`; [] without one, for no switch,
    and for a note of another switch, such as one a build that keeps no note left when it
    cleared that switch's split."""
    note = detail.get(SPLIT_UNRECORDED)
    if not switch or not isinstance(note, dict) or note.get("switch") != switch:
        return []
    keys = note.get("keys")
    return [str(k) for k in keys[:UNRECORDED_KEYS_MAX]] if isinstance(keys, list) else []


__all__ = [
    "ACCESS_LISTS_MIGRATION",
    "ACCESS_SWITCH_MIGRATION",
    "ACK_DUE_AT",
    "ASSIGNED_SOURCE_MIGRATION",
    "BACKFILL_GATED_ABOVE",
    "BACKFILL_KEY_PREFIX",
    "BACKFILL_STATUSES",
    "BUDGET_UNAVAILABLE",
    "CHAT_KIND",
    "CHECKS_HELD_RECORDED",
    "CHECKS_HELD_SHOWN",
    "COLLECTION_WIDE_ACK",
    "CREDENTIAL_REVOKED",
    "CUT_ABSENCE_CHECK",
    "CUT_DOCUMENTS",
    "CUT_RATE_LIMITED",
    "CUT_READER_BOUND",
    "CUT_REASONS",
    "CUT_TIME",
    "DEFAULT_BACKFILL_DAYS",
    "DEFAULT_IDENTITY_KIND",
    "DERIVE_ALIASES_KEY",
    "DERIVE_ALIAS_REPAIR_KEY",
    "DERIVE_CONTROL_PREFIX",
    "DERIVE_KEY_PREFIX",
    "DISABLED_ACTION",
    "DISCOVER_ORG_WIDE",
    "DUPLICATE_REASON",
    "DUPLICATE_REASON_CHARS",
    "DOCUMENTS_BEFORE_GATE",
    "DOCUMENT_MAPS",
    "EVIDENCE_MODES",
    "EVIDENCE_ORG",
    "EVIDENCE_SOURCE",
    "FIRST_FULL_KEY",
    "GDRIVE_DEFAULT_INCLUDE",
    "GDRIVE_FORMATS",
    "GDRIVE_FORMATS_MIGRATION",
    "GDRIVE_MEDIA_KINDS",
    "GDRIVE_MIME_TYPES",
    "GDRIVE_ROLLING_MIGRATION",
    "GITHUB_BOARDS_MIGRATION",
    "GITHUB_SOURCE_MIGRATION",
    "GROUP_EVIDENCE",
    "HIDDEN_REGISTRATION",
    "IDENTITY_KIND",
    "IDENTITY_KIND_PATTERN",
    "IDENTITY_STREAM",
    "IDS_STATUSES",
    "IGNORE_LISTS",
    "ISSUE_EVENTS_MIGRATION",
    "ITEM_FIELDS",
    "KINDS",
    "KIND_OPTIONS_MIGRATION",
    "LAST_OK_AT",
    "LISTING_TITLE_RE",
    "LIMIT_ENUMERATION_INCOMPLETE",
    "LIMIT_GROUPS_NOT_EXPANDED",
    "LIMIT_LINK_SHARES_NOT_READ",
    "LIMIT_SELECTED_GROUPS_ONLY",
    "LIMIT_SINGLE_PRESENTER_ITEMS_HELD",
    "LINEAR_APP_CREDENTIAL_MIGRATION",
    "LINEAR_DATA_SETS",
    "LINEAR_DEFAULT_INCLUDE",
    "LINEAR_ISSUES_MIGRATION",
    "LINEAR_ITEM_BOUNDS",
    "LINEAR_LIFECYCLE_MIGRATION",
    "MAX_BOARD_NUMBER",
    "MAX_DEPTH",
    "MAX_DOCUMENTS_MIGRATION",
    "MAX_FOLDERS",
    "MAX_BACKFILL_DAYS",
    "MAX_IGNORE_CHARS",
    "MAX_IGNORE_ENTRIES",
    "MAX_ITEMS",
    "MAX_NOTION_EXCLUSIONS",
    "MAX_PAGE_STORE_IDS",
    "MAX_PROJECTS",
    "MAX_SLACK_CHANNELS",
    "MAX_TEAMS",
    "MAX_WALK_FOLDERS",
    "MAX_WORKSPACES",
    "MINING_ENABLED_AT",
    "MIRRORED_ACCESS",
    "MIRROR_ACCESS",
    "NAMESPACE_ACCESS",
    "NO_ACCESS_KEY",
    "NOTION_EXCLUSIONS",
    "NOTION_UNSHARE_MIGRATION",
    "NOTION_WORKSPACE_MIGRATION",
    "OBSERVED_ACCESS",
    "ORG_IDENTITY",
    "PASSED_STATUSES",
    "PAUSED",
    "POLICY_COLLECTION_WIDE",
    "POLICY_CURRENT_TEAM_ACCESS",
    "POLICY_NOT_STATED",
    "POLICY_OWNER_ONLY",
    "POLICY_PRESENTERS_LISTED",
    "POLICY_SOURCE_PERMISSION_CHECKED",
    "POLICY_UNAVAILABLE",
    "PRIVATE_CHANNEL_ID_RE",
    "PRIVATE_OPTION",
    "PULLS_STATUSES",
    "READS_AS",
    "READS_AS_MAX_CHARS",
    "READS_AS_MAX_PRINCIPALS",
    "REASON_AUTH_OFF",
    "REASON_MIRRORED_SOURCES_OFF",
    "REASON_WORKER_COPIES_OFF",
    "REASON_WORKER_PAUSED",
    "RECHECK_AFTER_S",
    "RECHECK_AGE_MIGRATION",
    "REPOSITORY_STATUSES",
    "REVOKED_CLOCK_KEYS",
    "REVOKED_PURGE_MIGRATION",
    "ROLLING_MINING_MIGRATION",
    "ROW_KINDS",
    "SAMPLE_ITEMS",
    "SLACK_BACKFILL_MIGRATION",
    "SLACK_CHANNEL_ID_RE",
    "SLACK_MINING_NOTICE_MIGRATION",
    "SLACK_NAME_RULES_MIGRATION",
    "SLACK_PRIVATE_MIGRATION",
    "SLACK_SOURCE_MIGRATION",
    "SOURCE_ACTORS",
    "SOURCE_KEY_FIELDS",
    "SOURCE_PAUSE_MIGRATION",
    "SPLIT_UNRECORDED",
    "STATE_KEY_PREFIX",
    "SYNC_FIELDS",
    "SYNC_STATE_CONSUMER",
    "SYNC_STATE_COPY",
    "SYNC_WORKER_ACTOR",
    "TENANT_KEY",
    "TERMS_ATTESTATION_MIGRATION",
    "TIER_MIGRATION",
    "TOO_MANY_ENTRIES",
    "TRACKER_ID_RE",
    "UNRECORDED_KEYS_MAX",
    "UPSTREAM_DISABLED",
    "UPSTREAM_DISABLED_MIGRATION",
    "UPSTREAM_RIGHTS",
    "WHO_READS",
    "WORKER_KIND",
    "AccessRefused",
    "AccessRule",
    "EvidenceMode",
    "GroupEvidence",
    "KnowledgeSource",
    "MappedSource",
    "WorkerSourceHistory",
    "access_rule",
    "accountable_forgotten",
    "backfill_state_at",
    "blocked_reason",
    "changed_alone",
    "changed_fields",
    "channel_ids",
    "check_filters",
    "check_item_counts",
    "check_tracker_items",
    "clear_disabled",
    "collection_wide",
    "config_from_items",
    "data_sets",
    "dependency_hold_of",
    "disabled_error",
    "disabled_record",
    "discovers_org_wide",
    "fits_id_list",
    "full_request_waits",
    "governed",
    "group_evidence_option",
    "group_evidence_value",
    "group_of",
    "has_home",
    "has_private_containers",
    "hidden_words",
    "home",
    "id_list_config",
    "identity_options",
    "include_in",
    "include_media_prefixes",
    "include_mime_types",
    "is_assigned",
    "is_observed",
    "is_worker_source",
    "item_bounds",
    "item_data_sets",
    "item_derive_keys",
    "item_ids",
    "item_key",
    "items_from_config",
    "json_object",
    "linear_mirrored",
    "mapped_groups",
    "mapped_users",
    "media_kind_of",
    "meeting_id_of",
    "max_items",
    "mining_enabled_option",
    "mirror_capable",
    "mirror_source_id",
    "mirror_synced",
    "mirror_uri",
    "mirror_uri_suffix",
    "named_count",
    "names_teams",
    "normalize_name",
    "notion_item_rules",
    "object_option",
    "observed_limits",
    "options_in",
    "org_identity_option",
    "owner_only",
    "page_store_id",
    "parse_config",
    "parse_data_sets",
    "parse_include",
    "parse_items",
    "parse_reads_as",
    "paused_option",
    "private_access",
    "private_slack",
    "probed_items",
    "prompt_not_before",
    "propose_item",
    "reads_as_added",
    "reads_issues",
    "reads_mime",
    "recheck_after",
    "recording_mirrored",
    "repositories_shown",
    "require_propose_patterns",
    "revoked_clock_cleared",
    "revoked_purge_at",
    "same_address_copies",
    "same_registration",
    "served",
    "shown",
    "shown_status",
    "single_item",
    "slack_mirrored",
    "source_id_tag",
    "source_metadata",
    "source_not_found",
    "source_tag",
    "source_tags",
    "stale_walk_keys",
    "state_key",
    "stored_config",
    "stored_reads_as",
    "stored_uri",
    "sync_of",
    "sync_of_state",
    "sync_shown",
    "sync_shown_state",
    "takes_later_matches",
    "takes_recheck",
    "text_option",
    "turn_mapped",
    "unique_items",
    "unknown_keys",
    "unread_file_note",
    "unrecorded_keys",
    "user_of",
    "valid_name",
    "wire_kind",
    "with_option",
    "worker_source_marker",
    "write_home",
]
