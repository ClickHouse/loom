"""Which sources mine decisions from their documents, and when a document is mined
(docs/features/knowledge.md#mining-decisions). Pure: no I/O.

A source mines when it is eligible and its switch is on. Eligible: an active source whose
documents Loom stores: one shown to every reader of its namespace, native
(`sources.served`) or assigned to a worker subject (a mapped, table or push source
included), or a per-item source (`mines_per_item`), whose copies live in the namespace's
mirror, each read by the people its own list admits, while no window bounds them
(`refusal`, `window_refuses`). A per-item document's decisions live in the mirror too and
are read only by the people the list of the item they were mined from admits; those mined
there before a window bounded the copies are stamped by the governance pass's rolling leg
and purged with the window. A person's connected account is never mined: its person
connected it for their own reads. A source this build serves keeps its switch in its row's
`mine_decisions`, and a rolling one also needs an admin's act that turned mining on for it
(`mining_enabled_at`): a stored switch alone never mines a rolling source, whose
decisions, confirmed or not, are purged with its window. An assigned or per-item source
keeps its switch in `mine_decisions` of its controls row's mining options: every
assignment rewrites its registration row's options, and a mirrored source's row holds a
switch no admin chose for it. Absent reads off.

A namespace whose `mine_uploads` is on also mines its uploads: the documents no source
wrote (no `source:` tag) and no other writer of its own documents (`SOURCE_ACTORS`), as one
source of the namespace that no registry row holds (`uploads_source`), with the
deployment's quiet period and daily budget.

The `decision_mining` worker mines a source's documents newest said time first. A thread
(a chat, an issue or an email thread) waits the source's quiet period after its last
message, so a conversation still going is mined once it settles; a machine-authored
document is never mined. A chat document waits while its channel's members were not told,
by a notice that names mining, that a model reads it (`notice_hold`), the one check every
model read of a source's words makes.

A source's mining options narrow what it mines (`not_mined_for`): a selection names the
containers mined by field, a chat source's channels and a tracker's or a code host's
projects and labels as its documents name them, and exclusion rules keep out a document
holding one of a facet's values, judged only once its facets are derived at its revision.
Each source also spends within a daily budget; a document left waiting for it is queued,
never dropped.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from server.core.errors import BadConfigError
from server.core.ifc import machine_authored as machine_author
from server.knowledge.domain import mining_defaults, rolling, slack
from server.knowledge.domain.kinds import github, linear
from server.knowledge.domain.recording_copies import SUMMARY_FORMAT
from server.knowledge.domain.source_controls import MiningOptions, mining_options, mining_switch
from server.knowledge.domain.sources import (
    CHAT_KIND,
    MIRROR_ACCESS,
    NAMESPACE_ACCESS,
    SOURCE_ACTORS,
    KnowledgeSource,
    is_assigned,
    is_worker_source,
    served,
    source_tags,
)
from server.memory.domain import lineage
from server.memory.domain.decision_rederive import OPERATION as REDERIVE_OPERATION

# The migration that creates loom.decision_mining: the worker mines, and an update writes
# an assigned source's switch, only once every live process runs it, since an older one
# mines in its sync pass and its controls write drops the mining options
# (schemas/migrations/488_decision_mining.sql).
DECISION_MINING_MIGRATION: Final = 488
# The migration that creates loom.decision_mining_spend: an add or an update writes a
# source's mining options only once every live process runs it, since an older one mines
# with no budget or selection (schemas/migrations/490_decision_mining_spend.sql).
MINING_SPEND_MIGRATION: Final = 490
# The migration that adds `loom.namespaces.mine_uploads`: a write that sets the switch
# waits for every live process to run it, since an older build's registry write resets
# the column (schemas/migrations/491_namespace_mine_uploads.sql).
MINE_UPLOADS_MIGRATION: Final = 491
# The migration that adds `loom.decision_mining.compare_keys`: a mining asks another link
# scope's documents to compare its decisions again only once every live process runs it,
# since an older one writes the row without the column and settles a row mined at its
# revision without mining it (schemas/migrations/504_decision_mining_compare_keys.sql).
COMPARE_ASKS_MIGRATION: Final = 504
# The ledger operation the decision mining worker books each document's run to, under the
# source it mined (`args['source_id']`).
LEDGER_OPERATION: Final = "worker.decision_mining"
# The ledger operations whose rows book a source's work on its items to the source
# (`args['source_id']`): a decision mining run, a re-derivation's call, and a source
# worker's calls that prove its turn. A per-item source's rows go only where marked spend
# goes (`source_names.spend_marked`).
ITEM_WORK_OPERATIONS: Final = (
    LEDGER_OPERATION,
    REDERIVE_OPERATION,
    *(
        f"knowledge.source.worker.{call}"
        for call in ("claim", "commit", "put", "put_batch", "put_identities", "renew", "stored")
    ),
)
# The kind and the name of a namespace's uploads as the source they are mined as. No
# registered source holds the name: a source's name is lower-case letters, digits, `-`
# and `_`.
UPLOADS_KIND: Final = "uploads"
UPLOADS_NAME: Final = "(uploads)"
# The UUID namespace of each namespace's uploads id (`uploads_source_id`).
_UPLOADS_IDS: Final = uuid.UUID("20804667-b385-4559-a31c-235a3a2a5825")
# The origins whose documents are threads that wait the quiet period.
THREAD_ORIGINS: Final = frozenset({"chat", "email", "issue"})
# The `ingested_format` of a document the store wrote from another one: a meeting's
# summary is a machine-written account of a transcript that is mined itself.
MACHINE_FORMATS: Final = frozenset({SUMMARY_FORMAT})
CONNECTED_NOT_MINED: Final = "A person's connected account is never mined for decisions."
NOT_STORED: Final = "Decisions are mined only from a source whose documents Loom stores."
ROLLING_NOT_MINED: Final = (
    "A per-item rolling Drive source is not mined while its rolling_days window bounds its copies."
)
WINDOWED_NOT_MINED: Final = (
    "A per-item source is not mined while its terms bound how long its copies are kept."
)
# A document that waits at its revision (its chunks are not searchable yet, its channel's
# notice is pending, or its own label cannot be stored or read yet) is chosen again after
# a wait that doubles from the first to the last.
FIRST_WAIT_S: Final = 60  # not a setting: an embedding lag is seconds to minutes
LAST_WAIT_S: Final = 1800  # not a setting: a backfill lag may take hours


# Why a row waits in state `queued`: its source spent its daily budget, or the budget is 0.
QUEUED_SPENT: Final = "budget"
QUEUED_PAUSED: Final = "paused"
# Why a row is skipped by its source's mining options.
NOT_SELECTED: Final = "not_selected"
EXCLUDED: Final = "excluded"
# Why a row of a source with exclusion rules waits: its document's facets are not derived
# at its revision yet.
FACETS_PENDING: Final = "facets_pending"
# The container fields a selection names, each with the native kinds whose documents name
# its containers and how: a chat document by the channel id its address holds (''), a
# tracker's or a code host's by its kind tags of that prefix (a project's name, a
# repository's owner/name, a label's name).
SELECT_FIELDS: Final[Mapping[str, Mapping[str, str]]] = {
    "channels": {CHAT_KIND: ""},
    "projects": {"linear": linear.PROJECT_TAG, "github": github.REPOSITORY_TAG},
    "labels": {"linear": linear.LABEL_TAG, "github": github.LABEL_TAG},
}


def mines_per_item(src: KnowledgeSource) -> bool:
    """Whether `src` is a per-item source whose mining switch lives in its controls: its
    copies live in its namespace's mirror, each read by the people its own list admits (a
    mirrored source with a shared or crawl credential, a worker assignment with mirrored
    access, an observed source), and no person connected it for their own reads. Whether
    such a source may mine is `refusal`'s: a rolling one never does."""
    return (
        src.access in MIRROR_ACCESS
        and src.credential_mode != "connected"
        and (is_assigned(src) or not is_worker_source(src))
    )


def switch_in_controls(src: KnowledgeSource) -> bool:
    """Whether `src` keeps its mining switch in its controls row's mining options: an
    assigned or a per-item source."""
    return is_assigned(src) or mines_per_item(src)


def refusal(src: KnowledgeSource) -> str:
    """Why `src`'s documents are never mined, as an update that turns mining on is refused;
    '' when they may be. Judged on the source's kind, access and credential, whatever its
    switch."""
    if mines_per_item(src):
        return ROLLING_NOT_MINED if rolling.rolling_of(src) is not None else ""
    if served(src) or (is_assigned(src) and src.access == NAMESPACE_ACCESS):
        return ""
    return CONNECTED_NOT_MINED if src.credential_mode == "connected" else NOT_STORED


def refuse(why: str, mine_decisions: bool | None, options_sent: bool = False) -> None:
    """Refuse mining turned on, or mining options sent (`options_sent`), for a source
    whose documents are never mined (`why`, `refusal`'s sentence; '' when they may be):
    BAD_CONFIG with that sentence, its reason the field sent."""
    if why and (mine_decisions or options_sent):
        raise BadConfigError(why, reason="mine_decisions" if mine_decisions else "mining")


def eligible(src: KnowledgeSource) -> bool:
    """Whether `src` may mine: an active source `refusal` does not refuse."""
    return src.active and not refusal(src)


def switch_of(src: KnowledgeSource, mining_json: str, *, windowed: bool = False) -> bool:
    """Whether mining is turned on for `src`: a source this build serves, its row option,
    for a rolling one only once an admin turned mining on for it (`mining_enabled_at`); an
    assigned or a per-item source, its controls option (`mining_json`, as stored; off when
    absent or unreadable), never the row option a mirrored source was stored with, and for
    an assigned source under a window (`windowed`) only once an admin set it, a per-item
    one never (`window_holds`). Off for any other source."""
    if served(src):
        return src.mine_decisions and (
            rolling.rolling_of(src) is None or bool(src.mining_enabled_at)
        )
    if switch_in_controls(src):
        return mining_switch(mining_json) and not (windowed and window_holds(src, mining_json))
    return False


def window_refuses(src: KnowledgeSource) -> bool:
    """Whether a window over the copies of `src` keeps its documents from ever being mined:
    a per-item source a worker feeds, whose decisions live in its namespace's mirror
    (`WINDOWED_NOT_MINED`). Those it mined there before the window are stamped by the
    governance pass's rolling leg and purged with it. Its window is the caller's read
    (`source_windows.window`)."""
    return is_assigned(src) and mines_per_item(src)


def window_holds(src: KnowledgeSource, mining_json: str) -> bool:
    """Whether a window over the copies of `src` holds its switch off: an assigned source
    whose stored switch no admin set (`mining_defaults.SET_BY_ADMIN`), its origin's
    default included, since the decisions it mines are removed with the window; and one
    the window refuses whatever its switch (`window_refuses`). A native rolling source
    mines only once an admin turned mining on for it (`switch_of`). Its window, from its
    terms in force, is the caller's read (`source_windows.window`)."""
    if not is_assigned(src):
        return False
    reason = mining_defaults.stored_reason(mining_options(mining_json))
    return window_refuses(src) or reason != mining_defaults.SET_BY_ADMIN


def mines(src: KnowledgeSource, mining_json: str, *, windowed: bool = False) -> bool:
    """Whether the mining worker mines `src`'s documents: eligible, and switched on
    (`switch_of`, an assigned source under a window when `windowed`). `mining_json` is the
    source's stored mining options (`Controls.mining_json`), which only an assigned or a
    per-item source reads."""
    return eligible(src) and switch_of(src, mining_json, windowed=windowed)


def served_mines(src: KnowledgeSource) -> bool:
    """`mines` for a caller that reads no controls: whether `src` is a source this build
    serves (`sources.served`) that mines, by its row's switch. False for an assigned or a
    per-item source, whose switch is in its controls: a caller that may hold one calls
    `mines`."""
    return mines(src, "")


def uploads_source_id(org: str, namespace: str) -> str:
    """The id a namespace's uploads are mined under: the same in every process and pass,
    and never a registered source's (those are random)."""
    return str(uuid.uuid5(_UPLOADS_IDS, f"{org}\n{namespace}"))


def uploads_source(org: str, namespace: str) -> KnowledgeSource:
    """A namespace's uploads as the source the worker mines them as, for its lease, its
    mining rows, its spend and its ledger rows. It is never stored, so no registry row,
    controls row or sync state names it, and no source check admits it (`served`,
    `is_assigned` and `eligible` are false): the namespace's `mine_uploads` is its switch."""
    return KnowledgeSource(
        org=org,
        namespace=namespace,
        name=UPLOADS_NAME,
        kind=UPLOADS_KIND,
        source_id=uploads_source_id(org, namespace),
        credential_mode=UPLOADS_KIND,
        mine_decisions=False,
    )


def is_uploads_source(src: KnowledgeSource) -> bool:
    """Whether `src` is a namespace's uploads (`uploads_source`): no registered source's
    name holds a parenthesis."""
    return src.name == UPLOADS_NAME


def may_be_uploads_id(source_id: str) -> bool:
    """Whether `source_id` may be a namespace's uploads id (`uploads_source_id`), which
    only computing it for that namespace tells: a registered source's id is random."""
    try:
        return uuid.UUID(source_id).version == 5
    except ValueError:
        return False


def is_upload(tags: Iterable[str], actor: str) -> bool:
    """Whether a document with `tags` whose newest row `actor` wrote is an upload: no
    source wrote it, so none of its tags is a `source:` tag, and no other writer of its own
    documents did (`SOURCE_ACTORS`)."""
    return actor not in SOURCE_ACTORS and not source_tags(list(tags))


def uploads_label(namespace: str) -> str:
    """The name a summary shows for a namespace's uploads as a source."""
    return f"Uploaded files in {namespace}"


def notice_entries(src: KnowledgeSource, detail: Mapping[str, Any]) -> Mapping[str, Any]:
    """The channel entries `notice_hold` reads for `src`, from its sync state's `detail`
    (`slack.mining_entries`); none for a source of another kind."""
    if src.kind != CHAT_KIND:
        return {}
    return slack.mining_entries(detail, source_mines=served_mines(src))


def notice_hold(src: KnowledgeSource, uri: str, entries: Mapping[str, Any]) -> slack.MiningHold:
    """Why no model may read the document of `src` at `uri` now, because the people who
    wrote it were not told that a model reads them: for a chat source, its channel's hold
    in the source's channel entries (`entries`, `notice_entries`): `notice` while its
    members were not told, `no_entry` when the source records no entry for it or the
    address names no channel. '' when one may, and for every other kind, whose documents
    no channel notice covers."""
    if src.kind != CHAT_KIND:
        return ""
    address = slack.parse_address(uri)
    if address is None:
        return "no_entry"
    return slack.mining_hold(entries, address.channel_id, source_mines=served_mines(src))


def origin_of_doc(md: Mapping[str, Any]) -> str:
    """Where a document's words were said (`lineage.origin_of`, every origin told apart):
    `meeting`, `chat`, `email`, `issue` or `document`."""
    return lineage.origin_of(md, widened=True)


def ripe_at(said_at: datetime, origin: str, quiet_s: int) -> datetime:
    """When a document said at `said_at` may be mined: a thread once `quiet_s` passed
    since its last message, anything else at once."""
    return said_at + timedelta(seconds=quiet_s) if origin in THREAD_ORIGINS else said_at


def machine_authored(meta: Mapping[str, Any]) -> bool:
    """Whether a document's text was written by a machine: its author kind is a bot's or
    an agent's, or it is a summary the store wrote from another document
    (`MACHINE_FORMATS`), which `lineage.item_type_of` reads as an ordinary document."""
    return machine_author(str(meta.get("author_kind") or "")) or (
        meta.get("ingested_format") in MACHINE_FORMATS
    )


def mined_revision(head: Mapping[str, Any]) -> str:
    """The revision a document is mined at: its source revision, with the hash of its text
    when its metadata records one (`text_sha256`: a page store's page and a folder's
    native document), since such a copy can be written again at the same revision with
    other text. An upload that records neither is mined at the hash of its title and text
    (`content_sha256`), since a rechunk, a reindex or the same text sent again stores it at
    a new revision; a row stored without that hash, at its revision."""
    text = str(head.get("text_sha256") or "")
    revision = str(head.get("source_revision") or "")
    if not (text or revision) and is_upload(head.get("tags") or (), str(head.get("actor") or "")):
        return str(head.get("content_sha256") or int(head.get("revision") or 0))
    return f"{revision}@{text}" if text else revision


def said_at_of(
    meta: Mapping[str, Any], last_said: datetime | None, written_at: datetime
) -> datetime:
    """When a document was last said: its last message's time (`last_said`, from its
    turn map), else its item time, else its creation time, else `written_at`."""
    return (
        last_said
        or lineage.item_time_of(meta)
        or lineage.time_at(meta, "source_created_at")
        or written_at
    )


def wait_s(waits: int) -> int:
    """The wait before a document that already waited `waits` times at its revision is
    chosen again."""
    return min(FIRST_WAIT_S << min(waits, 16), LAST_WAIT_S)


def select_fields(src: KnowledgeSource) -> frozenset[str]:
    """The fields a selection of `src`'s documents may name: those its kind's documents
    carry, for a native source; none for another, whose documents a worker writes."""
    if not served(src):
        return frozenset()
    return frozenset(f for f, kinds in SELECT_FIELDS.items() if src.kind in kinds)


def not_mined_for(
    options: MiningOptions,
    kind: str,
    uri: str,
    tags: Iterable[str],
    facets: Mapping[str, Sequence[str]] | None,
) -> str:
    """Why `options` keep a document of a `kind` source from being mined, or from being
    mined yet: NOT_SELECTED when a field the selection names lists none of the containers
    the document names (each field named must match); with exclusion rules, FACETS_PENDING
    while its facets are not derived at its revision (`facets` None), since it may hold an
    excluded value, and EXCLUDED when it holds a value a rule lists for its facet
    (`facets`: the document's values by facet); '' when it is mined."""
    kept = list(tags)
    for name, wanted in options.select.items():
        prefix = SELECT_FIELDS.get(name, {}).get(kind)
        if prefix is None:
            continue  # a later build's field for the kind: read as unset, never as no match
        if not wanted & _containers(prefix, uri, kept):
            return NOT_SELECTED
    if not options.exclude:
        return ""
    if facets is None:
        return FACETS_PENDING
    for facet, values in options.exclude:
        if values.intersection(facets.get(facet, ())):
            return EXCLUDED
    return ""


def _containers(prefix: str, uri: str, tags: Iterable[str]) -> frozenset[str]:
    """The containers a document at `uri` with `tags` names, by its field's `prefix` for
    the source's kind (`SELECT_FIELDS`): a chat document's channel for ''."""
    if not prefix:
        return frozenset({slack.channel_of(uri)} - {""})
    return frozenset(t[len(prefix) :] for t in tags if t.startswith(prefix))
