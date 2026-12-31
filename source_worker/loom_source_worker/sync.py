"""One turn of one document source: claim it, compare the upstream's listing with what
the source holds, upload what changed, report what the upstream no longer serves, and
commit.

The engine is the only caller of a reader and of the Loom client. It sends one op at a
time, holds one document in memory and at most one batch of uploads (`batch_entries`
documents, 16 MiB of JSON or the channel's cap), writes no file, keeps no sync state
between turns and logs no claim, title or text. The server's state row is the truth: a
turn that stops anywhere is resumed by the next claim from the last committed
checkpoint.

A claim names the documents on the source's exclusion list. The turn drops them from
each page of the listing before anything else, so one costs no fetch and no upload and
is in no count and no observation. The list is that claim's: the next turn reads its own.
A listed document that moved to an excluded id is not uploaded either, and its listed
copy is retired as for any move.

A document a reader fetched with its upstream's access list reaches only a server that
stores lists, one whose claim answer lists `access_lists` among its `server_features`.
Any other server would keep the copy for every reader of the namespace, so the document
is not uploaded and counts `withheld_n1`. On a mirrored source (the turn's `access`)
each put carries the document's list, and one without a list is answered
`access_missing`; a namespace source's puts carry none, as its namespace admin chose
every reader of the namespace. A mirrored turn sends a document again when the list its
copy holds was read more than half the turn's `permission_lag_bound_s` ago, so the list
is read again before readers stop trusting it, and such a refresh spends none of the
turn's uploads: a put answers it `unchanged`, and a batch, which writes the copy whole,
`stored`. A reader whose listed revision names when the list was read
(`sync_types.RevisionCarriesAccess`) is not asked again: a list read again upstream is a
new revision, so a copy at the listed revision holds the newest list there is, and a
document listed at a new revision of its copy's content is such a refresh too. A
document at no revision is sent at every turn, as no revision names its text, and while
its copy, also at none, has a list due, it is taken for such a refresh whatever changed.
A reader that finds no list it can read for a document, or one read upstream too long
ago, sends none of it: the document counts `access_missing` or `acl_stale`, and its copy
keeps the list it holds until that one is too old to read.

A document a complete full listing no longer names loses its copy, unless the reader
says absence retires nothing (`absence_retires`): such an upstream marks each document
it removes, which the listing reports gone, and may drop a row it no longer keeps. The
copy of a dropped row stays as it was made, so such a listing says it judged every copy
(`absence_checked`) only when it named each one. The last commit of its turn says
absence retires nothing, so the server holds no retirement for the source.

A put carries a document's `created_at` and `source_author` only to a server that stores
them, one whose claim answer lists `put_dates`. An older server would drop both, and the
document is put again only at its next revision, so it would keep neither until then.

A put, or a batch's entry, carries a document's `partition`, the container or region its
reader names, only to a server that judges the absent share per partition, one whose
claim answer lists `partitions`; to such a server a copy put with another partition than
the one listed is changed, and is put again within `documents_per_turn`. The commits that
report a complete listing's absent copies declare how many each partition lost
(`counts.absent_by_partition`). The server reads each observation's partition from the
copy and holds the groups over their share by name: the turn sends no further
observation of a copy stored with a held name, and goes on with the others. The pooled
group '' stops only the copies of no partition: the server also pools the copies of small
partitions, which the turn goes on reporting and the server goes on holding.

A server whose claim answer lists `put_batch` takes the turn's uploads in batches: each
waits in the batch until it holds `SyncLimits.batch_entries` of them or the next would
pass its byte bound, and every batch is sent before a commit moves the checkpoint, so a
checkpoint never passes an upload that was not answered. Each answer is counted as a put
of it alone. The batch is also sent with the turn's first upload to an id with no copy,
whose answer says whether the namespace is over its budget, and with its first past the
room the claim names for new copies, whose answer says whether the source is at its cap,
before the turn fetches more such documents. When the uploads reach the turn's bound
while the batch holds some of them, it is sent and the bound read again, so a mirrored
refresh spends none of it, as by put. Such a turn stops listing and fetching earlier, by
the op's own bound (BATCH_TIMEOUT_S) or by half its reading time when that is less, the
time the batch its deadline cuts has to answer before the last commit's reserve: in a
claim of 390 s or more an answer at its first try lands before the reserve, and in a
shorter one an answer slower than half the reading time can outlast it. A wait an entry
asks that would end past that deadline ends the turn as a rate limit does, and past it
no batch is sent again, for a split, a failed entry or a wait, nor any batch once a call
of the turn answered past it (`_Turn._flush`). The claim lists `batch_past_refusals`, so
a server that reads it answers a batch past an entry refused for its own document before
the bulk write's checks. The absence check after a listing that completed sends no batch
and keeps that time, and so does a turn that binds a revision of the spec, which lists
nothing. A reader failure that ends the turn sends the batch too, except when the
binding is gone or its access revoked: what the turn read is stored as its puts would
have stored it. A batch is sent under its own idempotency key, a digest of the claim and
the batch's number in the turn: a call whose answer was lost is sent again with the same
key and answered as the first was, and what an answer left unanswered goes in the next
batch, under the next key. A server that answers the op as unknown, a replica of an
older build while builds are replaced, takes the batch and the rest of the turn's
uploads by put, none past the turn's deadline.

A batch carries at most BATCH_THREADS threads, issue or email, the server's bound: it
writes each alone, at a put's cost.

Each call of the reader (a page of the listing, a fetch, a removal or move check) is a
step the turn's share of its source's upstream budget allows first (`budget.Pacer`). A
reader that makes more than one upstream call in a step (`sync_types.CallsPerStep`) has
the share allow each call after the first as a step too, and each call of a removal
check, the first included, so a check that calls nothing spends no step; any other
sends the rest at its own pace. The exchanges with the server renew the share when it
is due, and `renew` does when none is; a server that answers no share leaves the steps
unpaced. A renewal the server does not answer, from a build without the op or over its
rate limit, is a wait and never ends the turn. A turn whose share runs out while its
reader waits to send a call inside a step (`sync_types.CallsPerStep`), before the turn
moved its source on, ends `timeout` when the share's rate alone, one interval for each
step since the listing's first (`budget.Pacer.spaced_s`), reaches the turn's length
(`_Turn._stalled`): the next turn would start that step again and stop at the same
call. A pause or a share of 0 the server answered, and a qualification before the
listing, do not count, as the next turn may read on without them.

A reader whose own pace lets its next request start only past the turn's deadline
(`sync_types.StepSpent`) ends the step at once: `_Turn._note_rest` and `_Turn._stalled`
say how the turn ends.

A reader whose upstream answers that an upstream admin turned its API off ends the turn
`upstream_disabled`, with what the mapping says that admin does to turn it on again,
only against a server that lists `upstream_disabled` among its `server_features`. Any
other server knows no such error: the turn ends `upstream_unavailable`.

A fetch that fails for its one document costs that document: it is counted `failed`
under its reason, which every commit of the turn carries once one failed
(`failed_reasons`), and the turn goes on. A fetch whose failure the next pass may not
meet, an upstream outage or a call past its deadline (`TRANSIENT`), costs its document
too, and CONSECUTIVE_TRANSIENT_MAX of them in a row end the turn with the last one's
code, the page they were on not committed. A page with such a failure keeps the cursor
where it was, so the next turn lists the page again, as many turns as the claim's
`cursor_hold_left` allows; the last commit then says `held`. Past them the turn moves on
and the document stays counted failed. The upstream's rate limit ends the turn
at once at any call: the page it was on is not committed, so neither its removals nor
its cursor are, and the last commit reports the limit.

A reader that says `removal_needs_proof` (`sync_types.RemovalNeedsProof`) proves a
removal only once the conformance harness proved it for the spec, as the claim's
`proven` names and, in a turn that qualifies the spec, its own report proves too: the
turn acts on its `gone` answers only under `removal_evidence`, and retires the copies a
complete listing leaves unnamed only under `complete_enumeration`, as for a reader whose
absence retires nothing otherwise. A server that names neither proves nothing, and the
turn retires nothing on such a reader's word.

A reader whose upstream reports another API version than its mapping was reviewed
against ends the turn `api_version_changed`, with the version reported as
`observed_api_version`, only against a server that lists `api_version_hold`. Any other
server knows no such error: the turn ends `mapping_changed`, which a person also clears
by assigning the source the reviewed mapping's profile.

A claim whose turn names `qualify`, from a server that lists `contract_v2` among its
`server_features`, has the conformance harness qualify the source's spec before the
listing (`conformance.harness.qualify`): its recorded fixtures, then live checks against
the upstream, within QUALIFY_BUDGET_S. Each call a live check makes of the reader is a
step of the turn's share. What ends the turn at a step (an upstream rate limit, a stop,
a lost claim) ends it once the report is made, and no live check after it calls the
upstream. The turn's last commit carries the report as `qualification`, with its
`person_listing` result only for a server that lists `person_listing` among its
`server_features`. A harness that fails costs the turn nothing: the report says so. When a
mirrored source's `qualify` names a `canary` and the report passes `document_permissions`,
the turn puts that access probe before the listing, keeps its id out of the absence check,
and its last commit says whether the put was stored (`canary_put`); the server reads it
and retires it.

Every last commit to a server that lists `contract_declared` carries the contract the
bound spec declares (`conformance.contract`) as `contract`, so a commit an older server
dropped is repaired by the next one. An older server is never sent it. Likewise every
last commit to a server that lists `link_patterns` carries the link pattern the spec
declares as `link_pattern`, and one that carries a report the harness's check of that
pattern as `link_pattern_check`.

A claim whose `qualify` names `revision` binds a revision of the source's spec the
worker holds beside the assigned one, for a namespace admin to approve once it
qualifies. Such a turn qualifies the revision, puts the access probe its `qualify`
names, lists nothing and puts nothing else; its last commit carries the report, the
revision's contract as `revision_contract` and its link pattern, and keeps the cursor
and the counts. A revision with no `conformance` block claims no word, and its report
says so.

A backend that reads users and groups (`sync_binding.ReadsIdentities`) asks for identity
turns too. Such a turn reads the source's users and groups through the backend's
identity reader, one step of the turn's share an upstream page, and sends them with
`put_identities` in pages of the op's bounds, the last with `done`; a document turn
never calls an identity reader. A turn whose backend runs no identity reader for the
source ends at once with `no_identity_reader`, and one whose channel takes puts shorter
than `IDENTITY_PUT_MIN_BYTES` with `internal`.

A reader with a field profile (`sync_types.Profiled`) reads each record through it. A
document it built through another profile, or none, is not uploaded, and neither is one
whose record the profile could not be applied to: each counts `profile_refused`. Every
revision is compared and put with the profile folded in (`field_profile.revision`), so a
changed profile sends each document again at the next pass that lists it. Each commit
of such a turn carries what the profile dropped and redacted.

A document's declared links and facets (`SyncDocument.entry_links`, `.entry_facets`)
ride its upload, by put or in a batch, and the server keeps the well-formed ones with the
copy. Those the reader could not read and those the server did not keep count
`links_invalid` and `facets_invalid`, and what the copy's derive did not store, as each
answer counts it, `links_invalid`, `links_refused` by reason, `links_capped` and
`facets_dropped`, which the source's sync block shows. A reader that reads under a table contract
(`sync_types.ReportsContract`) has every commit of the turn once it is bound carry it as
`table_contract`, with what the profile does with the table's access columns and what the
turn's contract checks found, also when they ended the turn, unless the turn binds a
revision of the spec: the server stores the last commit's. A turn whose profile ignores
the access columns sends a commit before its first upload, from which the server
withholds a source no person acknowledged, so no copy of the turn reaches every reader
first. An older server ignores all three and names them ignored; one that stores the
contract but reads no access columns stores the last commit's without them.

A reader that converts a document's HTML counts the elements the conversion left out,
by kind (`SyncDocument.dropped`). Each commit once the turn has counted one carries the
turn's total so far as `dropped_elements`. It needs no feature word: a server that does
not read the field names it ignored, and the next commit to one that does carries the
whole total.

An issue thread's record (`issue_thread`) reaches only a server whose claim answer lists
`issue_thread_put`; any other counts it `withheld_n1`, and so is a record the reader
could not build, whose reason such a server would refuse. A record the server's format
refuses (`invalid_format`) fails its document under that reason. An email thread's
record (`email_thread`) likewise reaches only a server that lists `email_thread_put`,
and only from a mailbox the claim answer names admitted: the turn sends nothing of a
thread from a mailbox it withholds, or from a source whose answer names no mailbox, and
counts it `mailbox_refused`, as it counts a put the server refused for its mailbox. Such
a thread's copies stay as they are, and a listing that names it retires none of them.

A document a reader fetched as a file in an object store (`SyncDocument.original`)
reaches only a server whose claim answer lists `originals`; any other counts it
`withheld_n1` and is sent nothing of it. Its first put names the file without its bytes,
and the server answers whether it needs them: a copy read from the same bytes, a file
still being transcribed and a format the deployment reads nothing of cost no read of the
store. Only a put answered `upload_required` reads the file, and only when the turn has
the time left to carry its size at ORIGINAL_MIN_BYTES_PER_S: the bytes stream from the
reader to the server's upload, checked against the row's size and SHA-256 on the way,
and a second put names the upload. A file's puts go alone, never in a batch, as each
answer decides what the turn does next. A streamed upload is never sent twice in a
turn. A file that is missing, refused or not as its row states is counted and sent
again at the next listing that names it; none of these is an observation, so no failure
of the store retires a copy. A read the store fails for now, an outage or a request past
its own timeout (`TRANSIENT`), costs its row as such a fetch does, and
CONSECUTIVE_TRANSIENT_MAX such reads in a row end the turn. Only a put that stored a
copy, or that sent a file to its transcription, spends one of `documents_per_turn`: the
next turn sends neither again. A server that cannot take a file for now, busy
(`OVERLOADED`) or with no extractor answering a put of it (`extractor_unavailable`), ends
the turn `internal` at its row, as a busy server ends a text put's: the cursor stays
before the row, and the next turn, after the source's back-off, lists it again.

In three cases a turn gives up a file it reached, and either ends at it or passes it
(`_Turn._give_up`):

- No time left for the file ends the turn `partial`; a passed file counts `too_large`.
- A put that names the file's upload answered `extractor_unavailable`, as for a file the
  extractor never finishes, ends the turn `internal`; a passed file counts `failed`.
- A read the store refuses for its signature before it took any read the credential
  signed, by serving it or by refusing it with a code other than the signing's, ends the
  turn `reconnect_required`, as a wrong secret does; a passed file counts
  `object_refused`. A store that writes a key's path otherwise than the signer refuses
  that key alone, so only a key with a character other than letters, digits, `.`, `_`,
  `-` and `/` is passed.

Each document the turn fetched as a file counts once in `objects_audio`, `objects_video`
or `objects_document`, by its media type. A row the reader refused to fetch, such as one
outside the profile's buckets or with broken object columns, and a file withheld from
the server are in none of them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import functools
import gzip
import hashlib
import itertools
import json
import logging
import random
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, NamedTuple, get_args

from . import email_thread, field_profile, issue_thread
from .budget import Pacer, Step
from .conformance import harness
from .loom_client import (
    BATCH_TIMEOUT_S,
    DOCUMENT_AND_IDENTITY_TURNS,
    MAX_RATE_WAIT_S,
    ORIGINAL_TIMEOUT_S,
    ClaimLost,
    LoomError,
    LoomOps,
    OpsUnavailable,
    RateLimited,
    answered_error,
)
from .page_step import PageStep
from .sync_binding import ReadsIdentities, SyncBackend, SyncBinding
from .sync_types import (
    ONE_DOCUMENT,
    ORIGINAL_MIN_BYTES_PER_S,
    ORIGINAL_RESERVE_S,
    CallsPerStep,
    ConfirmsAbsence,
    FollowsMoves,
    IdentityGroup,
    IdentityPage,
    IdentityReader,
    IdentityUser,
    Listed,
    ObjectMismatch,
    ObjectMissing,
    ObjectRefused,
    OriginalReader,
    Paced,
    Page,
    Profiled,
    ReaderCode,
    ReaderError,
    ReadsMailboxes,
    ReadsMailboxMembers,
    ReadsThreads,
    RemovalNeedsProof,
    ReportsContract,
    ReportsOptions,
    RevisionCarriesAccess,
    SignatureRefused,
    SourceReader,
    StepSpent,
    SyncAccess,
    SyncDocument,
    Withheld,
)

if TYPE_CHECKING:
    from .conformance.fake_upstream import Faults, Recorded
    from .conformance.spec import Word

log = logging.getLogger(__name__)

# The turn stops reading this long before its claim ends, so its last commit lands.
COMMIT_RESERVE_S = 30
# An identity turn stops reading this long before its claim ends: its last put may also
# retire the groups the turn did not send, then count the source's readers past the
# per-reader group cap, a count the server stops at 60 s.
IDENTITY_RESERVE_S = COMMIT_RESERVE_S + 65
# How long a caller waits before the next claim when the server gave no hint.
POLL_INTERVAL_S = 300
# Observations one commit carries at most: the commit op's bound.
OBSERVATIONS_PER_COMMIT = 40
# Document ids one `stored` call names at most, and the longest id it takes, in
# characters: the stored op's bounds.
STORED_IDS_PER_CALL = 500
_ID_CHARS = 2048
# A text over this many bytes is sent as one gzip member.
GZIP_ABOVE_BYTES = 64 * 1024
# The put op's bounds on a title and a link, in characters, on a time and on an author.
_TITLE_CHARS, _LINK_CHARS, _TIME_CHARS, _AUTHOR_CHARS = 4096, 2048, 40, 512
# How often a line about a claim that got no turn is logged again.
_CLAIM_LOG_EVERY_S = 86_400
# The word of a claim answer's `server_features` that says a put takes `access` and
# stores it.
ACCESS_LISTS = "access_lists"
# The word that says the server stores a qualification report a last commit carries.
CONTRACT_V2 = "contract_v2"
# The word that says a put takes `created_at` and `source_author` and stores them.
PUT_DATES = "put_dates"
# The word that says the server stores the contract a last commit declares.
CONTRACT_DECLARED = "contract_declared"
# The word that says the server stores a last commit's link pattern and its check.
LINK_PATTERNS = "link_patterns"
# The word that says a put takes a file uploaded under the turn's claim.
ORIGINALS = "originals"
# The access probe's three fields, as `qualify.canary` names them.
_CANARY_FIELDS = ("document_id", "member", "group")
# The word that says the server serves `knowledge.source.worker.put_batch`.
PUT_BATCH = "put_batch"
# The JSON of the puts one batch carries at most, in bytes.
BATCH_BYTES = 16 * 1024 * 1024  # not a setting: half the server's default request cap
# The threads one batch carries at most: the server writes each alone, at a put's
# cost, and refuses a call with more.
BATCH_THREADS = 20  # not a setting: the put_batch op's wire contract
_THREAD_TYPES: Final = frozenset({issue_thread.MEDIA_TYPE, email_thread.MEDIA_TYPE})
# The word that says a commit takes the error `upstream_disabled` and its
# `disabled_action`.
UPSTREAM_DISABLED = "upstream_disabled"
# The capability words of a claim's `proven` that make a reader's removals evidence when
# it says `removal_needs_proof`: its `gone` answers, and what its complete listing leaves
# unnamed.
REMOVAL_EVIDENCE: Final[Word] = "removal_evidence"
COMPLETE_ENUMERATION: Final[Word] = "complete_enumeration"

# The codes of a fetch whose failure the next pass may not meet: the upstream fails or a
# call passed its deadline. Each costs its document, as a code of ONE_DOCUMENT does.
TRANSIENT: frozenset[ReaderCode] = frozenset({"upstream_unavailable", "timeout"})
# not a setting: fetches in a row that fail with a code of TRANSIENT read as an outage of
# the upstream, which ends the turn, and so do such reads of files from their store.
CONSECUTIVE_TRANSIENT_MAX = 3
# The reason a document is counted `failed` under when a follow-up call of its fetch
# failed.
FOLLOW_UP_FAILED = "follow_up_failed"
# The reason of a document whose text is not UTF-8.
INVALID_TEXT = "invalid_text"
# The codes of a thread's record the reader could not build.
_SHAPE_CODES: Final[frozenset[ReaderCode]] = frozenset(
    {"shape_record_incomplete", "shape_column_invalid"}
)
# The fetch failures after which the reader's own removal check is asked about a copy:
# an answer that holds no document, or says it is not there, is no removal by itself.
_ASKS_REMOVED = frozenset({"protocol", "not_found"})
# The word that says a commit takes the error `api_version_changed` and its
# `observed_api_version`, and holds the source blocked with both versions shown.
API_VERSION_HOLD = "api_version_hold"
# The word that says the server decides a mail source's mailboxes from the evidence a
# last commit carries.
MAIL_SOURCES = "mail_sources"
# The word that says a put takes `partition`, a stored copy answers it, a commit takes
# `counts.absent_by_partition`, and the absent share is judged per partition.
PARTITIONS = "partitions"
# The put op's bound on a partition, in characters, and the partitions a commit's
# `counts.absent_by_partition` names at most.
_PARTITION_CHARS, _PARTITIONS_MAX = 128, 256

_COUNTS = (
    "listed",
    "uploaded",
    "unchanged",
    "too_large",
    "failed",
    "over_cap",
    # Those of `over_cap` that moved and hold a copy the limit left as it was made: at
    # the id listed, when the limit kept out the id they moved to, or at the id they
    # moved to, when the id listed holds none.
    "over_cap_moved",
    "over_budget",
    # The copies a full listing that completed no longer names, all of them: the server
    # measures that total against the share of a source one turn may retire.
    "absent",
    # Documents of a mirrored source with no usable list: the server did not store the
    # upload, or the reader read none and sent nothing.
    "access_missing",
    # Documents the reader sent nothing of: their list was read upstream longer ago than
    # the source's permission lag.
    "acl_stale",
    # Documents with an access list, a file or an issue or email thread's record, that
    # were not sent to a server that stores none of them.
    "withheld_n1",
    # Email threads not sent, or not stored, as the source's guard does not admit their
    # mailbox.
    "mailbox_refused",
    # Email threads of a mirrored source not stored: their list hashes otherwise than
    # their mailbox's latest member report (a member change the next pass sends again),
    # that report is missing or was of an incomplete listing, or the list is past the
    # server's entry cap. A thread whose mailbox this turn listed incompletely is not
    # sent, and counts `mailbox_members_unknown`.
    "access_mismatch",
    "mailbox_members_unknown",
    "acl_too_large",
    # The links and facet values of the turn's puts that were not kept with their copy:
    # the reader could not read them, or the server found them malformed; and the links
    # the copies' derives held back or found invalid.
    "links_invalid",
    "facets_invalid",
    # The links past their copy's cap and the facet values the copies' derives did not
    # store. The links the relation registry refused are counted apart, by reason
    # (`_Turn._links_refused`).
    "links_capped",
    "facets_dropped",
    # Files handed to transcription, waiting for it.
    "queued",
    # Files of a format the deployment reads nothing of.
    "no_extractor",
    # Files missing from their store, not as their row states them, refused by the store
    # to the worker's credential, and named outside what the reader may read.
    "object_missing",
    "object_mismatch",
    "object_refused",
    "object_outside",
    # Files the extractor or the transcriber refused.
    "extraction_failed",
    # The files the turn fetched, by media type: audio, video, and any other. A row the
    # reader refused to fetch, such as one outside the profile's buckets, and a file
    # withheld from the server are in none of them.
    "objects_audio",
    "objects_video",
    "objects_document",
)
# The count of a file whose media type is of each top-level type; `objects_document`
# for any other.
_MEDIA_COUNTS: Final = {"audio": "objects_audio", "video": "objects_video"}
# What a put may answer besides `stored`; each is a count of the same name.
_PUT_COUNTED = frozenset(
    {
        "unchanged",
        "too_large",
        "over_cap",
        "over_budget",
        "access_missing",
        email_thread.MAILBOX_REFUSED,
        email_thread.ACCESS_MISMATCH,
        email_thread.MEMBERS_UNKNOWN,
        "acl_too_large",
    }
)
# What a put of a file may answer besides `stored`, `upload_required` and
# `extractor_unavailable`; each is a count of the same name.
_ORIGINAL_COUNTED = _PUT_COUNTED | {
    "queued",
    "no_extractor",
    "object_mismatch",
    "extraction_failed",
}
# What a put answers when the source holds the document at its revision afterwards.
_PUT_HELD = frozenset({"stored", "unchanged"})
# What a put of the access probe answers when a later turn may store it: the namespace's
# model budget, or the cap a server of the release before counts the probe toward.
_PROBE_PUT_AGAIN = frozenset({"over_budget", "over_cap"})
# Those that keep a document back for its access list: each is a count of its name.
_WITHHELD: Final[frozenset[str]] = frozenset(get_args(Withheld))
# The codes of a fetch that send nothing of the document and leave its copy as it is:
# each is a count of its name.
_HELD_BACK = frozenset({"too_large", "object_outside", *_WITHHELD})
# The codes a commit's `error` may name.
_TURN_ERRORS = frozenset(
    {
        "reconnect_required",
        "access_revoked",
        "mapping_changed",
        "tool_not_allowed",
        "server_off",
        "rate_limited",
        "upstream_unavailable",
        "timeout",
        "protocol",
        "internal",
        # Sent only to a server that lists `UPSTREAM_DISABLED`.
        "upstream_disabled",
        # Sent only to a server that lists `API_VERSION_HOLD`.
        "api_version_changed",
    }
)
# A put the server refused for the one document it carries, and the code of a batch entry
# answered `failed` for itself: the address is taken, the document is invalid, its
# source's secret policy refuses a value in it or a derived source's document declares
# no label, or a required regression suite holds its text until results for it are
# recorded. The document is counted failed under the code in lower case, the turn goes
# on, and it is sent again when a listing names it: the next full listing at the latest.
_ONE_PUT = frozenset({"CHECKS_REQUIRED", "SOURCE_ADDRESS_TAKEN", "VALIDATION_FAILED"})
# Every reason a turn counts a failed document under (`_Turn._fail`), which a commit's
# `failed_reasons` names: a code of a fetch that costs its document and is no count of its
# own, a follow-up's failure, a text that is not UTF-8, an issue thread's record the
# server's format refused and a refusal of a put of that document alone. The server takes
# a closed set of reasons and refuses a commit that names another, so a reason added
# later is sent only to a server that lists a `server_features` word for it, as
# UPSTREAM_DISABLED is for its error: a record's three reach only a server that lists
# `issue_thread_put`. A file whose upload the server lost before the put that names it,
# and one passed for a put no extractor answered (`_Turn._give_up`), count `failed` under
# no reason: the set names none for either.
FAILED_REASONS: Final[frozenset[str]] = frozenset(
    {
        *(ONE_DOCUMENT | TRANSIENT) - _HELD_BACK - {"profile_refused"},
        FOLLOW_UP_FAILED,
        INVALID_TEXT,
        issue_thread.INVALID_FORMAT,
        *(code.lower() for code in _ONE_PUT),
    }
)
# A put longer than the server, or a limiter in front of it, takes in one request.
_PUT_TOO_LARGE = "PAYLOAD_TOO_LARGE"
# An upload whose bytes the server found other than the SHA-256 it was sent with.
_UPLOAD_MISMATCH = "CHECKSUM_MISMATCH"
# The code a turn ends with at a put of a file no extractor answered, which its log line
# names apart from a channel to Loom that failed (`UNAVAILABLE`).
_NO_EXTRACTOR = "EXTRACTOR_UNAVAILABLE"
# The refusals of a whole batch that one of its entries can cause: the request is over a
# cap, or the op's input refuses a field of the entry. That entry, sent alone, is counted
# as a put the server refused for it (`_Turn._count_refused`).
_BATCH_REFUSED = frozenset({_PUT_TOO_LARGE, "VALIDATION_FAILED"})
# The entry of a batch's answer that a smaller call would take: the embedder refused a
# window of what is left without naming it, or the texts up to the entry pass the call's
# bound. The server answers it for an entry with others before or after it in the call.
_BATCH_SPLIT = "BATCH_SPLIT"
# A claim answer's `turn_kind` for a turn that reads a source's users and groups.
IDENTITIES = "identities"
# What one put_identities carries at most: the op's bounds. A put's held groups
# (`member_groups`) are bounded in all as its members are.
USERS_PER_PUT = 1000
GROUPS_PER_PUT = 500
MEMBERS_PER_PUT = 50_000
HELD_GROUPS_PER_PUT = 50_000
# The members one group may carry; a larger group is sent incomplete, with none.
MEMBERS_PER_GROUP = 20_000
# The groups one group may hold; a group holding more is sent incomplete, with no member
# and no held group: its members could not be read whole.
HELD_GROUPS_PER_GROUP = 1000
# The other addresses a user carries and the addresses a group carries; past them the
# first distinct ones are sent. Sending fewer only leaves addresses unmatched.
EMAILS_PER_USER, EMAILS_PER_GROUP = 50, 16
# A put's JSON at most when the channel takes more (`SyncLimits.max_put_bytes`): half the
# server's default request cap of 32 MiB, which a put at every count bound above exceeds.
IDENTITY_PUT_BYTES = 16 * 1024 * 1024
# What a put's arguments hold beside its users and groups, at most: the scope, the page's
# number and flags, and the budget's fields.
_IDENTITY_FRAME_BYTES = 4096
# The shortest put an identity turn runs with: the frame and the longest row `_narrowed`
# leaves, every field at its longest in characters JSON writes as 12 bytes
# (test_identity_turn pins it). A channel that takes less could not carry such a row, so a
# turn on it ends before it reads.
IDENTITY_PUT_MIN_BYTES = 20 * 1024
# The error an identity turn ends on when its channel takes puts shorter than that.
_PUT_TOO_SHORT = "internal"
# The longest id, name and email a put takes; a user or group past it is left out, a
# name past it is cut, and an email past it is no email.
_ID_MAX, _NAME_MAX, _EMAIL_MAX, _GROUP_ID_MAX = 256, 256, 320, 320
# The error an identity turn ends on when the worker runs no identity reader.
NO_IDENTITY_READER = "no_identity_reader"

# When the line about a server without the turn ops was last logged, on `now`'s clock.
_unavailable_logged_at: float | None = None
# When the line about a claim that failed was last logged, by the failure's code.
_claim_failed_logged_at: dict[str, float] = {}


@dataclass(frozen=True)
class SyncLimits:
    """`documents_per_turn`: uploads one turn sends at most. `max_put_bytes`: the
    longest put the backend's channel carries, as the JSON of its arguments; None for a
    channel with no cap. `batch_entries`: the uploads one put_batch call carries at
    most, 1 to 500, to a server that serves it."""

    documents_per_turn: int = 500
    max_put_bytes: int | None = None
    batch_entries: int = 500


@dataclass(frozen=True)
class TurnReport:
    """What one call did. `outcome` is `none` (no source was due), `unavailable` (the
    server does not serve the turn ops), `done` (the turn's last commit landed), `lost`
    (the claim was lost, and no further op was sent) or `stopped` (the server refused an
    op, and the turn is left to end by its age)."""

    outcome: str
    # Seconds until the next claim is worth sending; 0 after a turn, unless the server
    # paced it.
    retry_after_s: int = 0
    # With `none`: the caller's sources that wait for a person, as the claim named them.
    attention: list[dict[str, str]] = field(default_factory=list)
    # With `done`: the last commit's `listing` and `error`.
    listing: str = ""
    error: str = ""
    counts: dict[str, Any] = field(default_factory=dict)
    # Why the turn's failed documents failed, by reason.
    failed_reasons: dict[str, int] = field(default_factory=dict)
    # Whether the turn kept its cursor on a page with a document that may read at the
    # next pass.
    held: bool = False
    # Copies the turn's commits retired.
    retired: int = 0
    # Listed documents with no copy the turn sent no put: older than the earliest item
    # time the server stores a new copy at (the source's retention and first-run window).
    kept_out: int = 0
    # The reader's own counts for the turn, from a reader that reports them.
    reader_stats: dict[str, int] = field(default_factory=dict)
    # The source's profile digest, and until when on the turn's `now` clock the claims
    # leave it out for the reader's own pace (`_Turn._note_rest`).
    paced_until: tuple[str, float] | None = None


class Resting:
    """The profiles a worker's claims leave out, each until the time its pace lets a
    request start (`TurnReport.paced_until`). A claim names profiles, not sources, so a
    profile left out is left out for each of its sources, beside a host those of its
    other connections too."""

    def __init__(self) -> None:
        # When each profile left out is back, on the turns' `now` clock.
        self._back: dict[str, float] = {}

    def note(self, report: TurnReport) -> None:
        if report.paced_until is not None:
            digest, back = report.paced_until
            self._back[digest] = back

    def claimable(self, digests: Iterable[str], at: float) -> list[str]:
        """The `digests` a claim at `at` names: each but those still left out then."""
        self._back = {digest: back for digest, back in self._back.items() if back > at}
        return [digest for digest in digests if digest not in self._back]

    def first_back(self) -> float | None:
        """When the first profile left out is back; None when none is."""
        return min(self._back.values(), default=None)


class _Spent(Exception):
    """The turn reached its document or time bound."""


class _GivenUp(Exception):
    """The turn gave up a file it cannot carry now (`_Turn._give_up`): a file the turn
    passes counts `count`, and a turn that stops at the file ends with `ended`."""

    def __init__(self, count: str, ended: Exception) -> None:
        super().__init__(count)
        self.count, self.ended = count, ended


class _Live:
    """The calls a turn's qualification makes of the upstream itself, each a step of the
    turn's share as a call of the turn's own reader is. What ends the turn at a step (the
    upstream's rate limit or another API version, a stop, a lost claim, a renewal that
    failed) is held in `ended`: every later call raises it again and sends nothing, and
    the turn raises it once the report is made."""

    def __init__(self, step: Callable[[], Awaitable[None]]) -> None:
        self._step = step
        self.ended: Exception | None = None

    def subject(self, subject: harness.Subject) -> harness.Subject:
        """`subject` with each reader of the upstream itself, and each run of a live
        operation there, read through this."""

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            reader = await subject.make_reader(upstream, faults)
            if upstream is not None:
                return reader
            if isinstance(reader, CallsPerStep):
                reader.before_call = self.step
            return _LiveReader(reader, self)

        live_ops = tuple(_LiveOperation(op, self) for op in subject.live_ops)
        return dataclasses.replace(subject, make_reader=make_reader, live_ops=live_ops)

    async def step(self) -> None:
        """Wait until the share allows one more step: before each call, and before each
        upstream call of a reader's step after its first (`sync_types.CallsPerStep`).
        The turn's deadline raises TimeoutError, which the harness reads as its own."""
        if self.ended is not None:
            raise self.ended
        try:
            await self._step()
        except _Spent:
            raise TimeoutError from None
        except Exception as e:  # a stop, a lost claim or a renewal that failed
            self.ended = e
            raise

    async def call[T](self, send: Callable[[], Awaitable[T]]) -> T:
        """`send`'s answer, sent once the share allows the step."""
        await self.step()
        try:
            return await send()
        except ReaderError as e:
            if e.code in ("rate_limited", "api_version_changed"):
                self.ended = e
            raise


class _LiveReader:
    """A reader of the upstream itself whose every call, each page of a listing
    included, is one of `live`'s."""

    # Read by no one: the turn paces to its share by the reader `bind` answered.
    budgeted: ClassVar[bool] = True

    def __init__(self, reader: SourceReader, live: _Live) -> None:
        self._reader, self._live = reader, live
        self.absence_retires = reader.absence_retires

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        pages = self._reader.list_since(checkpoint, full=full, deadline=deadline)
        try:
            while (page := await self._live.call(lambda: anext(pages, None))) is not None:
                yield page
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        return await self._live.call(lambda: self._reader.fetch(document_id, deadline=deadline))

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        if isinstance(self._reader, CallsPerStep):
            # It steps for the check's first call itself (`_Live.subject`).
            return await self._reader.removed(document_id, deadline=deadline)
        return await self._live.call(lambda: self._reader.removed(document_id, deadline=deadline))


@dataclass(frozen=True, slots=True)
class _LiveOperation:
    """`op`, whose run against the upstream itself is one of `live`'s calls."""

    op: harness.LiveOperation
    live: _Live

    @property
    def name(self) -> str:
        return self.op.name

    @property
    def deadline_s(self) -> float:
        return self.op.deadline_s

    @property
    def golden(self) -> Mapping[str, Any]:
        return self.op.golden

    @property
    def result_schema(self) -> Mapping[str, Any] | None:
        return self.op.result_schema

    def binding_read_only(self) -> bool:
        return self.op.binding_read_only()

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any:
        def send() -> Awaitable[Any]:
            return self.op.run(params, upstream=upstream, deadline=deadline)

        return await (send() if upstream is not None else self.live.call(send))


class _Upload(NamedTuple):
    """One upload of the turn: the put's arguments less the turn's own, the length of
    the put's JSON, the listed id of a document the upstream moved, whose copy is
    retired once the source holds the document at its new id ('' for none), whether it
    sends a searchable copy again for its list alone (`_Turn._for_list`), whether the
    source held a copy of the document, and the declared links and facet values the
    reader could not read, counted with its answer."""

    entry: dict[str, Any]
    size: int
    retires: str
    refresh: bool
    held: bool
    unread: tuple[int, int] = (0, 0)


class _Copy(NamedTuple):
    """One copy the source holds: the revision it was uploaded at, whether it can be
    searched, when its access list was read upstream ('' for none), and the partition it
    was put with ('' for none, and from a server that answers none)."""

    revision: str
    searchable: bool
    access_checked_at: str
    partition: str = ""


def _partition(partition: str) -> str:
    """A partition as a put sends it: at most _PARTITION_CHARS characters, and '' for one
    that holds a control character, which the op refuses."""
    if any(ord(c) < 32 or ord(c) == 127 for c in partition):
        return ""
    return partition[:_PARTITION_CHARS]


def _absent_by_partition(partitions: list[str]) -> dict[str, int]:
    """The absent count of each partition of `partitions`, one an absent copy: the
    _PARTITIONS_MAX largest, a copy of no partition left out."""
    counts: dict[str, int] = {}
    for partition in partitions:
        if partition:
            counts[partition] = counts.get(partition, 0) + 1
    largest = sorted(counts.items(), key=lambda counted: (-counted[1], counted[0]))
    return dict(largest[:_PARTITIONS_MAX])


def _read(answer: dict[str, Any], key: str, kind: type) -> Any:
    """`answer[key]`, which the op's output declares as `kind`. The generic op tool
    leaves an empty string or list out of an answer, so a missing one reads as empty."""
    value = answer.get(key)
    if value is None and kind in (str, list):
        return kind()
    if type(value) is not kind:
        raise LoomError("UNREADABLE")
    return value


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _canary(source: Mapping[str, Any]) -> dict[str, str] | None:
    """The access probe a claimed source's `qualify` names; None for none and for one
    that is not three non-empty texts."""
    qualify = source.get("qualify")
    canary = qualify.get("canary") if isinstance(qualify, dict) else None
    if not isinstance(canary, dict):
        return None
    fields = {key: canary.get(key) for key in _CANARY_FIELDS}
    if not all(isinstance(value, str) and value for value in fields.values()):
        return None
    return {key: str(value) for key, value in fields.items()}


def _features(claimed: dict[str, Any]) -> frozenset[str]:
    """What the server serves of the turn protocol: the claim answer's one list, which an
    older server leaves out."""
    answered = claimed.get("server_features")
    return frozenset(
        one for one in (answered if isinstance(answered, list) else []) if isinstance(one, str)
    )


def _binding_of(loom: LoomOps, source: dict[str, Any]) -> SyncBinding:
    """The binding a claim's `source` names."""
    items = _read(source, "items", list)
    bound = source.get("permission_lag_bound_s")
    return SyncBinding(
        org=loom.org,
        namespace=_read(source, "namespace", str),
        name=_read(source, "name", str),
        source_id=_read(source, "source_id", str),
        reader=_read(source, "reader", str),
        profile_digest=_read(source, "profile_digest", str),
        ref=_read(source, "ref", str),
        generation=_read(source, "generation", int),
        selection=_read(source, "selection", str),
        changed_since=_read(source, "changed_since", bool),
        items=tuple(_read(item, "id", str) for item in items if isinstance(item, dict)),
        # An older server names no access: its sources are all namespace ones.
        access="mirrored" if source.get("access") == "mirrored" else "namespace",
        # An older server names no bound.
        permission_lag_bound_s=bound if type(bound) is int and bound > 0 else 0,
        page_step=PageStep.from_claim(source),
    )


def _epoch(text: str) -> float | None:
    """`text`, an ISO 8601 time with an offset, in seconds since the epoch; None for
    any other text."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at.timestamp() if at.tzinfo is not None else None


# Why a listed document of a mover got no put: the item floor kept it out
# (`_Turn._unlocated`), beside the counts of `_count_unsent`.
_KEPT_OUT = "kept_out"


def _before(text: str, floor: float | None) -> bool:
    """Whether `text`, an ISO 8601 time with an offset, is strictly before `floor`
    (seconds since the epoch); a time that does not read is not."""
    at = _epoch(text)
    return floor is not None and at is not None and at < floor


def _log_claim_failed(code: str, at: float) -> None:
    """Log a claim that got no turn, once every _CLAIM_LOG_EVERY_S for each code. The code
    is the client's or the server's fixed one: no server text."""
    logged_at = _claim_failed_logged_at.get(code)
    if logged_at is None or at - logged_at >= _CLAIM_LOG_EVERY_S:
        _claim_failed_logged_at[code] = at
        log.warning("source claim failed: code=%s", code)


async def run_turn(
    loom: LoomOps,
    backend: SyncBackend,
    *,
    readers: list[str],
    digests: list[str],
    limits: SyncLimits,
    now: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: random.Random | None = None,
    wall: Callable[[], float] = time.time,
) -> TurnReport:
    """Claim one source and run its turn. `readers` and `digests` are what this worker
    runs and holds; `now` reads the clock a reader's deadline is measured on, and
    `sleep` waits on it for the turn's upstream share, renewed at points `rand` draws.
    `wall` reads seconds since the epoch, which a stored list's age is measured on."""
    global _unavailable_logged_at
    reads_identities = isinstance(backend, ReadsIdentities)
    try:
        if reads_identities:
            claimed = await loom.claim(readers, digests, DOCUMENT_AND_IDENTITY_TURNS)
        else:
            claimed = await loom.claim(readers, digests)
    except OpsUnavailable:
        at = now()
        if _unavailable_logged_at is None or at - _unavailable_logged_at >= _CLAIM_LOG_EVERY_S:
            _unavailable_logged_at = at
            log.info("the server does not serve the source turn ops; nothing is synced")
        return TurnReport("unavailable", retry_after_s=POLL_INTERVAL_S)
    except LoomError as e:
        # A worker whose claims all fail syncs nothing, and no status in Loom says so.
        _log_claim_failed(e.code, now())
        return TurnReport("none", retry_after_s=POLL_INTERVAL_S)
    if claimed.get("status") != "claimed":
        retry, attention = claimed.get("retry_after_s"), claimed.get("attention")
        return TurnReport(
            "none",
            retry_after_s=retry if type(retry) is int and retry > 0 else POLL_INTERVAL_S,
            attention=[
                {key: value for key, value in waiting.items() if isinstance(value, str)}
                for waiting in (attention if isinstance(attention, list) else [])
                if isinstance(waiting, dict)
            ],
        )
    if claimed.get("turn_kind") == IDENTITIES:
        if not isinstance(backend, ReadsIdentities):
            return TurnReport("stopped")  # never offered to a claim that did not ask
        pacer = Pacer(now=now, sleep=sleep, rand=rand)
        return await _identity_turn(loom, backend, claimed, limits, now, pacer)
    try:
        pacer = Pacer(now=now, sleep=sleep, rand=rand)
        turn = _Turn(loom, backend, claimed, limits, now, pacer, wall=wall, sleep=sleep)
    except LoomError as e:
        _log_claim_failed(e.code, now())  # a claim answer this build does not read
        return TurnReport("stopped")
    report = await turn.run()
    log.info(
        "source turn: source=%r reader=%s outcome=%s listing=%s error=%s calls=%s held=%s "
        "counts=%s failed_reasons=%s retired=%d kept_out=%d reader_stats=%s",
        turn.source,
        turn.reader,
        report.outcome,
        report.listing,
        report.error,
        turn.calls,
        report.held,
        report.counts,
        report.failed_reasons,
        report.retired,
        report.kept_out,
        report.reader_stats,
    )
    pacer = turn.pacer
    if pacer.active:  # a share paced the reader: no line for a turn nothing paced
        log.info(
            "budget: rps=%g renewals=%d paused=%.0fs", pacer.rps, pacer.renewals, pacer.paused_s
        )
    return report


class _Paced:
    """What both kinds of turn share: the claim, the turn's share of the upstream budget,
    its deadline, and the exchanges that carry and renew the share."""

    _loom: LoomOps
    _binding: SyncBinding
    _claim: str
    _deadline: float
    pacer: Pacer

    def _scope(self) -> dict[str, Any]:
        binding = self._binding
        return {"namespace": binding.namespace, "name": binding.name, "claim": self._claim}

    async def _exchange(
        self,
        send: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        arguments: dict[str, Any],
        *,
        renewal: bool = True,
        answers: bool = False,
    ) -> dict[str, Any]:
        """Send one op with the budget's fields: the renewal when one is due and
        `renewal` allows it, and with `answers` the rate-limit answers queued, which
        `commit`, `put`, `put_identities` and `renew` take. A document put carries none:
        its arguments were measured against the channel's bound without them, and the
        only answer a turn queues, the rate limit that ends it, rides on the last commit.
        An op that is not answered queues its answers again; the share an answer carries
        is taken."""
        pacer = self.pacer
        fields = pacer.fields(renewal=renewal and pacer.renewal_due(), answers=answers)
        try:
            answer = await send({**arguments, **fields})
        except LoomError:
            pacer.unsent(fields)
            raise
        pacer.take(answer)
        return answer

    async def _step(self) -> None:
        """Wait until the turn's share allows one more reader step, renewing it as it
        asks; `_Spent` at the turn's deadline."""
        while True:
            match await self.pacer.step(self._deadline):
                case Step.GO:
                    return
                case Step.SPENT:
                    raise _Spent
                case Step.RENEW:
                    await self._renew_due()

    async def _renew_due(self) -> None:
        """Renew the share the pacer asks to renew."""
        await self._renew()

    async def _renew(self) -> None:
        """Renew the share through `renew`. A build without the op, and a rate limit of
        the server's, answer no share: the pacer holds for one share's length, or for
        the wait asked, and renews again. The answers it carried are queued again."""
        pacer = self.pacer
        fields = pacer.fields(renewal=True)
        try:
            answer = await self._loom.renew({**self._scope(), **fields})
        except (OpsUnavailable, RateLimited) as e:
            pacer.unsent(fields)
            wait = e.retry_after_s if isinstance(e, RateLimited) else 0
            pacer.hold(wait or pacer.lease_s)
            return
        except LoomError:
            pacer.unsent(fields)
            raise
        if not pacer.take(answer):
            pacer.hold(pacer.lease_s)


class _Turn(_Paced):
    """One claimed turn: the claim, the source it binds and what was done so far."""

    def __init__(
        self,
        loom: LoomOps,
        backend: SyncBackend,
        claimed: dict[str, Any],
        limits: SyncLimits,
        now: Callable[[], float],
        pacer: Pacer,
        *,
        wall: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        source = _read(claimed, "source", dict)
        self._loom, self._backend, self._limits, self._now = loom, backend, limits, now
        self._wall, self._sleep = wall, sleep
        self._claim = _read(claimed, "claim", str)
        self._binding = _binding_of(loom, source)
        # The source as a log line names it: its namespace and name, never an item; and
        # the reader its profile names.
        self.source = f"{self._binding.namespace}/{self._binding.name}"
        self.reader = self._binding.reader
        self._full: bool = _read(source, "full", bool)
        # The cursor the server holds: the claim's, then that of each commit that landed.
        self._checkpoint: str = _read(source, "checkpoint", str)
        # The upstream ids on the source's exclusion list. A server that names none
        # excludes nothing here: its answer to an upload is what keeps a document out.
        self._excluded = frozenset(
            one for one in _read(source, "excluded", list) if isinstance(one, str)
        )
        # The earliest item time the server stores a new copy at, in seconds since the
        # epoch: a listed document older than it with no copy is not fetched. An older
        # server names none, and its answer to an upload is what keeps one out.
        self._floor = _epoch(_read(source, "item_floor", str))
        self._kept_out = 0
        self._seq = 0
        self._counts = dict.fromkeys(_COUNTS, 0)
        self._links_refused: Counter[str] = Counter()
        # Why the turn's failed documents failed, by reason.
        self._failed_reasons: Counter[str] = Counter()
        # The fetches in a row that failed with a code of TRANSIENT, the reads of a file
        # from its store in a row that did (`_original`), and whether one of the page
        # being read did.
        self._transient_run = self._failed_reads = 0
        self._page_transient = False
        # The turns that may still keep the cursor on a page with such a failure; an
        # older server names none, and the cursor moves on. Whether this turn kept it.
        hold_left = source.get("cursor_hold_left")
        self._hold_left = hold_left if type(hold_left) is int and hold_left > 0 else 0
        self._cursor_held = False
        # The capability words proven for the spec; a server that names none, or the
        # generic op tool that leaves an empty list out, proves none. The turn's own
        # qualification drops a removal word its report does not prove (`_qualify_spec`).
        proven = source.get("proven")
        self._proven = frozenset(
            one for one in (proven if isinstance(proven, list) else []) if isinstance(one, str)
        )
        # The listing's pages whose checkpoint a commit that landed carried, and the rows
        # they named, excluded and removed ones too, as the reader's estimate counts them:
        # how far the source's listing has come, which every commit carries. A page a
        # deadline cut, whose cursor the turn held, or whose commit failed is listed again
        # by the next turn, so it counts in neither. A commit of a position inside a page,
        # at a file the turn gave up (`_give_up`), counts the rows listed up to it, and
        # the page's own commit the rest.
        self._pages = self._passed = 0
        # The upstream's estimate of the documents the listing names, from its last page
        # that gave one; every commit carries it.
        self._estimate: int | None = None
        self._puts = 0
        self._retired = 0
        # After the first `over_cap` no new address is sent; after the first
        # `over_budget`, no put.
        self._at_cap = self._over_budget = False
        # Whether the server holds the turn's `absent` observations: it retires none of
        # them, so no further one is sent. Against a server that judges partitions, the
        # partitions it holds by name instead, whose copies get no further observation.
        self._absent_held = False
        self._held_partitions: set[str] = set()
        # The absent count by partition, declared once the absence check counted it.
        self._absent_by_partition: dict[str, int] = {}
        # Whether the turn's deadline cut the absence check of a listing that completed:
        # the last commit says so, and the server reads that listing as no evidence
        # about the copies it did not name.
        self._absence_cut = False
        # Whether the absence check of a listing that completed ran to its end, and, of a
        # reader whose absence retires nothing, found no copy the listing did not name:
        # the last commit says so, and only such a listing clears a held retirement or
        # the mark of a changed field profile. One resumed from a checkpoint runs none.
        self._absence_checked = False
        # Whether the bound reader's answers prove a removal only once its word is proven
        # (`RemovalNeedsProof`): the claim names it, and the qualification the turn ran, if
        # any, proves it (`_proven`).
        self._needs_proof = False
        # Whether the turn retires a copy the bound reader's listing does not name: not
        # for a reader whose absence retires nothing, nor for one that needs a proof of
        # `complete_enumeration` the turn does not hold (`_removes`). The last commit of
        # such a turn says so, and clears a retirement held before.
        self._absence_retires = True
        # Until when, on `now`, the claims leave the profile out for its reader's pace
        # (`_note_rest`).
        self._paced_until: float | None = None
        # Whether the turn moved its source on: a page committed, a file passed, or an
        # upload the next turn finds current (`_note_rest`, `_stalled`).
        self._moved_on = False
        # Whether the turn fetched a listed row since the commit that ended the last page,
        # and the legs of the listing in which it passed a file it gave up (`_give_up`).
        self._fetched = False
        self._passed_in: set[str] = set()
        # The bound reader, when it paces itself, and its pace once the turn's share
        # allowed the listing's first request (`_stalled`).
        self._paced: Paced | None = None
        self._paced_from = 0.0
        # The reader's `StepSpent` that cut the turn, with when on `now` its pace lets the
        # request it did not send start (`_bound`, `_note_rest`, `_stalled`).
        self._cut: tuple[StepSpent, float] | None = None
        # Whether the turn's deadline came while its reader waited for the share to send a
        # call inside a step (`_call_step`, `_stalled`), and the share's spacing before the
        # listing's first step (`budget.Pacer.spaced_s`).
        self._call_cut = False
        self._spaced_from = 0.0
        # Every copy the source holds, once the turn has read them all.
        self._whole: dict[str, _Copy] | None = None
        # The bound reader, when it reports its options and counts.
        self._reports: ReportsOptions | None = None
        # The bound reader, when it reads under a table contract.
        self._table_contract: ReportsContract | None = None
        # The bound reader, when it counts its calls.
        self._counter: CallsPerStep | None = None
        # The bound reader, when it reads each record through a field profile, and the
        # documents of the turn that did not pass it.
        self._profiled: Profiled | None = None
        self._profile_refused = 0
        # The elements the HTML conversion of the documents the turn fetched left out, by kind.
        self._dropped: Counter[str] = Counter()
        # The digest of the field profile the bound reader reads through, '' for none;
        # None until a reader is bound, so a turn that bound none names no profile.
        self._fields_digest: str | None = None
        # The bound reader, when it may fetch a listed document under another id.
        self._mover: FollowsMoves | None = None
        # The bound reader, when its listed revision names when the list was read.
        self._carries: RevisionCarriesAccess | None = None
        # The bound reader, when its complete listing may leave out a document that
        # moved while it ran and a copy its listing does not name is retired: a listing
        # whose absence retires nothing judges only the copies it named.
        self._confirms: ConfirmsAbsence | None = None
        # The listed documents of a mover that hold no copy and got no put, in listing
        # order, each with the count that stopped its put (`_count_unsent`) or
        # `_KEPT_OUT`: where each lives is asked only when a full listing needs it.
        self._unlocated: list[tuple[str, str]] = []
        # The observations of the page being read, which its commit carries.
        self._observed: list[tuple[str, str]] = []
        # What the server serves of the turn protocol: the claim answer's one list,
        # which an older server leaves out.
        features = _features(claimed)
        # Whether the server takes the error `upstream_disabled` and its action.
        self._disabled = UPSTREAM_DISABLED in features
        # Whether the server takes the error `api_version_changed` and the version seen.
        self._version_hold = API_VERSION_HOLD in features
        # Whether the server stores a put's access list, and whether this source's copies
        # are read by their lists (an older server names no `access`).
        self._lists = ACCESS_LISTS in features
        # Whether the server stores a put's creation time and author.
        self._dates = PUT_DATES in features
        # Whether the server stores a put's partition and judges the absent share by it.
        self._partitions = PARTITIONS in features
        # Whether the server takes a put of a file.
        self._originals = ORIGINALS in features
        # Whether the server composes each shape's record, by its media type; the media
        # type of the bound reader's records; and the mailboxes the claim names, and of
        # them those whose threads the server may store.
        self._composes = {
            issue_thread.MEDIA_TYPE: issue_thread.FEATURE in features,
            email_thread.MEDIA_TYPE: email_thread.FEATURE in features,
        }
        self._thread_type = ""
        self._mailboxes_named = source.get("mailboxes")
        self._admitted = email_thread.admitted(self._mailboxes_named) or frozenset()
        # Whether the uploads go in batches: true until a server answers put_batch as an
        # op it does not serve, or the turn binds a reader of files.
        self._batching = PUT_BATCH in features
        # Only a server that advertises the contract stores a report: an older one is
        # never sent one.
        qualify = source.get("qualify")
        self._qualify = isinstance(qualify, dict) and CONTRACT_V2 in features
        # Whether the server reads a report's `person_listing` result.
        self._person_listing = harness.PERSON_LISTING in features
        # Whether the turn binds a revision of the spec, which it qualifies and never lists.
        self._revision_turn = isinstance(qualify, dict) and qualify.get("revision") is True
        # When the turn stops reading: its last commit's reserve before the claim ends,
        # and in a turn that may send batches the time the batch its cut sends may take
        # to answer before that, the op's own bound or half the reading time of a
        # shorter turn. A revision turn lists nothing, so it sends no batch.
        read_s: int = _read(claimed, "turn_ends_in_s", int) - COMMIT_RESERVE_S
        sends_batches = self._batching and not self._revision_turn
        self._last_batch_s = min(BATCH_TIMEOUT_S, read_s / 2) if sends_batches else 0.0
        # How long the turn reads, from its claim to its deadline.
        self._length_s = read_s - self._last_batch_s
        self._deadline = now() + self._length_s
        # The uploads waiting for the next batch, the document ids they carry, the
        # length of their puts' JSON and the threads among them.
        self._pending: list[_Upload] = []
        self._pending_ids: set[str] = set()
        self._pending_bytes = 0
        self._pending_threads = 0
        self._batch_bytes = min(BATCH_BYTES, limits.max_put_bytes or BATCH_BYTES)
        # Whether a batch of the turn answered past its deadline: the time kept for one
        # call after it is spent, so no later call starts past the deadline (`_flush`).
        self._answered_late = False
        # The uploads to ids with no copy the turn queued for a batch, and the new
        # copies the claim says the source may still keep: the first such upload goes
        # at once, and so does the first past that room.
        self._new_queued = 0
        room = source.get("remaining_documents")
        self._room = room if type(room) is int and room > 0 else 0
        # A batch's key is `<prefix>:<number>`: the claim is a bearer secret, so the key
        # carries a digest of it, and the batches of the turn are numbered from 1.
        self._key_prefix = hashlib.sha256(self._claim.encode()).hexdigest()[:32]
        self._batches = 0
        # The report the turn's last commit carries, and the check of the spec's link
        # pattern, sent only to a server that stores it.
        self._qualification: dict[str, Any] | None = None
        self._links = LINK_PATTERNS in features
        self._link_check: dict[str, str] | None = None
        # Whether the server stores a declared contract, and the one the last commit sends.
        self._declares = CONTRACT_DECLARED in features
        self._contract: dict[str, Any] | None = None
        # A mail source's turn names its mailboxes; the last commit carries what the
        # reader reports of each.
        self._mail = MAIL_SOURCES in features and isinstance(self._mailboxes_named, list)
        self._mailbox_evidence: list[dict[str, Any]] | None = None
        # Whether the server checks a thread's list against its mailbox's member report and
        # reads `outside_bodies`; then each mapped mailbox's members as the evidence calls
        # read them (None for a listing that was not complete), and when.
        self._mail_terms = email_thread.MAIL_TERMS in features
        self._members: dict[str, tuple[str, ...] | None] | None = None
        self._members_read_at = ""
        self._mirrored = self._binding.access == "mirrored"
        # The access probe the turn's qualification names, put only where the server
        # reads copies by their lists, and whether the put was stored.
        self._canary = _canary(source) if self._qualify and self._mirrored and self._lists else None
        self._canary_put = False
        # A mirrored copy's list is read again once it is older than half the bound the
        # server trusts it for, unless the bound reader's revision carries the list.
        self._refresh_after_s = self._binding.permission_lag_bound_s // 2
        # The turn's share of the upstream budget, from a server that answers one.
        self.pacer = pacer
        pacer.take(claimed, features=features)

    @property
    def calls(self) -> str:
        """The calls the bound reader handed on to be sent (`CallsPerStep`), as the log
        line names them: '-' for a reader that does not count them."""
        return "-" if self._counter is None else str(self._counter.calls)

    def _counted(self) -> dict[str, Any]:
        """The turn's counts, with the links the relation registry refused, by reason,
        once there are any, what a reader's field profile did and the absent count by
        partition."""
        counts: dict[str, Any] = dict(self._counts)
        if self._links_refused:
            counts["links_refused"] = dict(self._links_refused)
        if self._absent_by_partition:
            counts["absent_by_partition"] = dict(self._absent_by_partition)
        if self._profiled is not None:
            done = self._profiled.field_counts
            counts.update(
                fields_dropped=done.fields_dropped,
                redactions_domain=done.redactions["domain"],
                redactions_mask=done.redactions["mask"],
                redactions_drop=done.redactions["drop"],
                profile_refused=self._profile_refused,
            )
        return counts

    def _revision(self, revision: str) -> str:
        """`revision` as the source holds a document read through the reader's profile."""
        digest = self._profiled.fields_digest if self._profiled is not None else ""
        return field_profile.revision(revision, digest)

    def _fail(self, reason: str) -> None:
        """Count one document `failed`, under `reason`, one of FAILED_REASONS."""
        self._counts["failed"] += 1
        self._failed_reasons[reason] += 1

    def _removes(self, word: Word) -> bool:
        """Whether the turn retires a copy on what the bound reader reports of a removal,
        which `word` proves: a reader that needs no proof, or `word` is proven
        (`_proven`)."""
        return not self._needs_proof or word in self._proven

    def _report(
        self, outcome: str, listing: str = "", error: str = "", retry_after_s: int = 0
    ) -> TurnReport:
        return TurnReport(
            outcome,
            retry_after_s=retry_after_s,
            listing=listing,
            error=error,
            counts=self._counted(),
            failed_reasons=dict(self._failed_reasons),
            held=self._cursor_held,
            retired=self._retired,
            kept_out=self._kept_out,
            reader_stats=self._reports.counters() if self._reports is not None else {},
            paced_until=(
                None
                if self._paced_until is None
                else (self._binding.profile_digest, self._paced_until)
            ),
        )

    async def run(self) -> TurnReport:
        listing, error, paced, action, observed = "partial", "", 0, "", None
        try:
            try:
                listing = await self._bind_and_sync()
                self._note_rest()
                if self._stalled():
                    error = "timeout"
            except ReaderError as e:
                error = e.code if e.code in _TURN_ERRORS else "protocol"
                if error == "upstream_disabled":
                    if self._disabled:
                        action = e.detail
                    else:
                        error = "upstream_unavailable"
                elif error == "api_version_changed":
                    if self._version_hold:
                        observed = e.detail
                    else:
                        error = "mapping_changed"
                if e.observation is not None:
                    # The upstream's rate limit: the last commit reports it before the
                    # share is released.
                    self.pacer.report(e.observation)
                if e.code not in ("reconnect_required", "access_revoked"):
                    # What the turn read under its binding is stored, as its puts would
                    # have stored it, and the checkpoint stays: the next turn fetches
                    # none of it again. A binding that is gone sends nothing more, and
                    # neither does one whose access the upstream revoked, as the last
                    # commit retires every copy of the source.
                    with contextlib.suppress(_Spent):
                        await self._flush()
        except ClaimLost:
            return self._report("lost")
        except OpsUnavailable:
            # A build without the op answered it, as one may while builds are replaced:
            # that is no failure of the source, so the last commit is not sent.
            return self._report("stopped")
        except RateLimited as e:
            # The server paces the source: the next turn goes on from the checkpoint,
            # after the wait the answer asked.
            paced = e.retry_after_s or POLL_INTERVAL_S
        except LoomError as e:
            # The source's status never names this code: the log does. It is the client's
            # or the server's fixed one: no server text.
            log.warning("source turn failed: source=%r code=%s", self.source, e.code)
            error = error or "internal"
        try:
            await self._commit(
                done=True,
                listing=listing,
                error=error,
                disabled_action=action,
                observed_api_version=observed,
            )
        except ClaimLost:
            return self._report("lost")
        except LoomError as e:
            # No status in Loom records a last commit that failed: the log names its code.
            log.warning("source turn not committed: source=%r code=%s", self.source, e.code)
            return self._report("stopped")
        return self._report("done", listing, error, paced)

    async def _bind_and_sync(self) -> str:
        """Bind the reader, qualify the spec when the claim asks, and unless the turn binds
        a revision read a mail source's mailbox evidence and sync: the last commit's
        `listing`."""
        reader = await self._backend.bind(self._binding)
        if not reader.budgeted and not self.pacer.declared:
            # An upstream that answers no rate limit is paced to a declared rate alone.
            self.pacer.off()
        self._reports = reader if isinstance(reader, ReportsOptions) else None
        self._table_contract = reader if isinstance(reader, ReportsContract) else None
        if isinstance(reader, Profiled) and reader.fields_digest:
            self._profiled = reader
        self._fields_digest = self._profiled.fields_digest if self._profiled else ""
        self._needs_proof = isinstance(reader, RemovalNeedsProof) and reader.removal_needs_proof
        self._gate_absence(reader)
        if isinstance(reader, FollowsMoves) and reader.follows_moves():
            self._mover = reader
        if isinstance(reader, ReadsThreads):
            self._thread_type = reader.thread_type
        self._paced = reader if isinstance(reader, Paced) else None
        if self._declares:
            self._contract = self._backend.declared_contract(self._binding)
        if isinstance(reader, RevisionCarriesAccess) and reader.revision_carries_access:
            # A copy at the listed revision holds the newest list the upstream has.
            self._refresh_after_s = 0
            self._carries = reader
        if isinstance(reader, OriginalReader) and reader.reads_files:
            # A file's puts go alone (`_original`): the turn sends no batch and keeps no
            # time for one, so it reads until its commit reserve and plans each file on
            # all of that.
            self._batching = False
            self._deadline += self._last_batch_s
            self._length_s += self._last_batch_s
            self._last_batch_s = 0.0
        if self._ignores_access_columns():
            # Before any upload, the access probe's included: from this commit the server
            # withholds a source no person acknowledged, so no copy of the turn is served
            # to every reader of the namespace first.
            await self._commit()
        if self._qualify:
            try:
                await self._qualify_spec()
            finally:
                # Also when a live check ended the turn: its last commit carries the report,
                # and `absence_retires` as that report leaves it.
                self._gate_absence(reader)
        if isinstance(reader, CallsPerStep):
            # Each call of a step after its first waits for the share too. Set after the
            # qualification, whose live readers wait through its own steps.
            reader.before_call = self._call_step
            self._counter = reader
        if self._revision_turn:
            return "partial"
        if self._mail:
            self._mailbox_evidence = await self._mailboxes(reader)
            if self._mail_terms and isinstance(reader, ReadsMailboxMembers):
                self._members = reader.mailbox_members()
                self._members_read_at = _utc_now().isoformat()
        return await self._sync(reader)

    def _ignores_access_columns(self) -> bool:
        """Whether the bound reader reads under a table contract whose profile reads none
        of the table's access columns (`acl_columns` other than `use`), in a turn of the
        source's own spec: such a turn reports it in a commit before its first upload."""
        if self._table_contract is None or self._revision_turn:
            return False
        return self._table_contract.contract_summary().get("acl_columns") not in (None, "", "use")

    def _gate_absence(self, reader: SourceReader) -> None:
        """Whether the turn retires a copy `reader`'s listing does not name
        (`_absence_retires`), and the reader that confirms such an absence first
        (`_confirms`): set once the reader is bound, and again after the turn's own
        qualification, which may leave `complete_enumeration` unproven."""
        self._absence_retires = reader.absence_retires and self._removes(COMPLETE_ENUMERATION)
        self._confirms = (
            reader if self._absence_retires and isinstance(reader, ConfirmsAbsence) else None
        )

    async def _mailboxes(self, reader: SourceReader) -> list[dict[str, Any]] | None:
        """The evidence of a mail source's mailboxes, as the reader reports it. A reader of
        email threads with no directory to ask, a table profile's, reports each mailbox the
        claim names with neither a type nor a credential's reach (`email_thread.unreported`).
        Any other reader that cannot read mailbox evidence reports none, so the server keeps
        each mailbox pending rather than unmapped by a mapping it does not have. The turn's
        deadline reached while the share holds a call back fails the read as a `timeout`,
        which ends the turn."""
        if not isinstance(reader, ReadsMailboxes):
            if self._thread_type == email_thread.MEDIA_TYPE:
                return email_thread.unreported(self._mailboxes_named)
            return None
        try:
            return await reader.mailbox_evidence(deadline=self._deadline)
        except _Spent:
            raise ReaderError("timeout") from None

    async def _qualify_spec(self) -> None:
        """Qualify the spec the turn binds, within the turn's deadline and
        QUALIFY_BUDGET_S, for the turn's last commit to carry the report; a spec that
        claims no word gets none. A harness that cannot run fails every claimed word
        `harness_error`. What ended the turn at a live check's step, an upstream rate
        limit included, is raised once the report is made, in place of any failure of
        the access probe's put but a lost claim, and ends the turn as at any step."""
        live = _Live(self._step)
        subject = None
        try:
            subject = self._backend.qualification_plan(self._binding)
            if subject is None:
                if self._revision_turn:
                    # The revision binds, and claims no word: an admin approves it on that.
                    report = harness.unclaimed(
                        self._binding.profile_digest, stage="live", now=_utc_now
                    )
                    self._qualification = report.wire()
                return
            # Imported here: watermark imports this module.
            from .conformance.watermark import STEPS

            deadline = min(self._deadline, self._now() + harness.QUALIFY_BUDGET_S)
            result = await harness.qualify(
                live.subject(subject), stage="live", deadline=deadline, now=_utc_now, steps=STEPS
            )
        except Exception as e:  # noqa: BLE001 — a failing harness must not cost the source its sync; the report says so
            log.warning("source qualification failed: %s", type(e).__name__)
            if subject is None:
                return
            result = harness.failed(subject, "harness_error", stage="live", now=_utc_now)
        self._qualification = result.wire()
        # The report is of the spec the turn binds and newer than the claim's: a removal
        # word it does not prove proves no removal in this turn either.
        self._proven -= {
            word for word in (REMOVAL_EVIDENCE, COMPLETE_ENUMERATION) if not result.proves(word)
        }
        if self._links:
            self._link_check = result.link_pattern_check()
        # The access probe goes with a report that passes `document_permissions`: only
        # the server's read of the probe confirms that word.
        if self._canary is not None and result.proves("document_permissions"):
            if not isinstance(live.ended, ClaimLost):  # no last commit follows a lost claim
                try:
                    await self._put_canary(self._canary)
                except LoomError as e:
                    # What ended the turn at a live check still ends it, for the last
                    # commit to report an upstream rate limit, unless no commit follows.
                    if live.ended is None or isinstance(e, ClaimLost):
                        raise
        if live.ended is not None:
            raise live.ended

    async def _put_canary(self, canary: Mapping[str, str]) -> None:
        """Put the access probe `canary`, a document whose list names its member and
        its group alone, for the server to read once the turn's last commit lands. A
        refusal of this one put is logged and the last commit says it was not stored;
        what ends a turn at any put ends it here, and the last commit then carries no
        report, so the next turn qualifies again rather than fail the word on a put
        that may pass when asked again. So do `over_budget`, the model gateway's refusal
        to embed it, and `over_cap`, which only a server of the release before answers
        for the probe, counting it toward the source's room."""
        document = SyncDocument(
            id=canary["document_id"],
            title="Loom access probe",
            text=f"Loom access probe {canary['document_id']}",
            link="",
            revision="1",
            modified_at="",
            access=SyncAccess(
                emails=(canary["member"],),
                groups=(canary["group"],),
                checked_at=_utc_now().isoformat(),
            ),
        )
        arguments = {**self._scope(), **text_put(document, with_access=True, with_dates=False)}
        try:
            answer = await self._exchange(self._loom.put, arguments)
        except LoomError as e:
            if e.code not in _ONE_PUT and e.code != _PUT_TOO_LARGE:
                self._qualification = None
                raise
            log.warning("source access probe not stored: source=%r code=%s", self.source, e.code)
            return
        status = answer.get("status")
        self._canary_put = status == "stored"
        if not self._canary_put:
            log.warning("source access probe not stored: source=%r status=%s", self.source, status)
        if status in _PROBE_PUT_AGAIN:
            self._qualification = None

    async def _commit(
        self,
        *,
        done: bool = False,
        listing: str = "partial",
        error: str = "",
        observations: list[tuple[str, str]] | None = None,
        checkpoint: str | None = None,
        passed: int = 0,
        ends_page: bool = False,
        disabled_action: str = "",
        observed_api_version: str | None = None,
    ) -> None:
        """Send one commit. `checkpoint` is the cursor it moves to; None keeps the
        cursor. The turn takes the cursor only when the commit landed, so a later commit
        never carries one that a failed commit asked for. A commit counts the `passed`
        rows the listing named up to its checkpoint and, with `ends_page`, the page that
        checkpoint ends; the turn keeps them only when it landed too, as it keeps the
        cursor. The last commit carries the reader's options and counts, from a reader
        that reports them, `absence_cut` when the deadline cut the absence check,
        `absence_checked` when that check ran to its end, `absence_retires` false
        when the turn retires no copy by absence (`_absence_retires`), `held` when the
        turn kept its cursor on a page with a document that may read at the next pass,
        and the evidence of a mail source's mailboxes (`mailbox_evidence`). Each commit
        once the reader is bound names the digest of its field profile, '' for none
        (`fields_digest`), each once a document failed says why the turn's failed so far
        (`failed_reasons`), each once a conversion left an element out carries the
        turn's `dropped_elements` so far, each once the reader estimated the listing's
        documents the estimate (`total_estimate`), and each from a reader that reads under
        a table contract that contract and what its checks found (`table_contract`). A
        server that does not read these names them ignored and records the rest.
        `disabled_action`, sent only when
        set, says what an upstream admin does to turn the API on again after
        `upstream_disabled`; `observed_api_version`, sent unless None, the version the
        upstream reported with `api_version_changed`."""
        if checkpoint is None:
            checkpoint = self._checkpoint
        pages, rows = self._pages + ends_page, self._passed + passed
        self._seq += 1
        arguments: dict[str, Any] = {
            **self._scope(),
            "seq": self._seq,
            "checkpoint": checkpoint,
            "counts": {**self._counted(), "pages": pages, "passed": rows},
            "done": done,
            "listing": listing,
            "error": error,
            "observations": [
                {"document_id": document_id, "kind": kind}
                for document_id, kind in observations or []
            ],
        }
        # A revision's reader is not the source's: nothing it reports of itself is sent.
        if done and self._reports is not None and not self._revision_turn:
            arguments["reader_options"] = self._reports.options()
            arguments["reader_stats"] = self._reports.counters()
        if self._table_contract is not None and not self._revision_turn:
            arguments["table_contract"] = self._table_contract.contract_summary()
        if done and self._absence_cut:
            arguments["absence_cut"] = True
        if done and self._absence_checked:
            arguments["absence_checked"] = True
        if done and not self._absence_retires:
            arguments["absence_retires"] = False
        if done and self._qualification is not None:
            arguments["qualification"] = harness.served(self._qualification, self._person_listing)
            if self._link_check is not None:
                arguments["link_pattern_check"] = self._link_check
        if done and self._canary is not None:
            arguments["canary_put"] = self._canary_put
        if done and self._contract is not None:
            # A revision's contract is the source's only once an admin approves it.
            arguments["revision_contract" if self._revision_turn else "contract"] = (
                self._declared_contract()
            )
        if done and self._links:
            arguments["link_pattern"] = self._backend.link_pattern(self._binding)
        if done and self._cursor_held:
            arguments["held"] = True
        if self._failed_reasons:
            arguments["failed_reasons"] = dict(self._failed_reasons)
        if done and self._mailbox_evidence is not None:
            arguments["mailbox_evidence"] = self._mailbox_evidence
        if done and self._members is not None:
            arguments["mailbox_members"] = [
                email_thread.member_report(address, members)
                for address, members in self._members.items()
            ]
        if disabled_action:
            arguments["disabled_action"] = disabled_action
        if observed_api_version is not None:
            arguments["observed_api_version"] = observed_api_version
        if self._fields_digest is not None and not self._revision_turn:
            arguments["fields_digest"] = self._fields_digest
        if self._dropped:
            arguments["dropped_elements"] = dict(self._dropped)
        if self._estimate is not None:
            arguments["total_estimate"] = self._estimate
        # The last commit releases the share: it asks for none.
        answer = await self._exchange(self._loom.commit, arguments, renewal=not done, answers=True)
        if answer.get("status") != "ok":
            raise LoomError("UNREADABLE")
        if "qualification" in arguments:
            # An older server drops the report and names it ignored: it answers no status.
            status = answer.get("qualification")
            log.info(
                "source qualification: source=%r status=%s",
                self.source,
                status if isinstance(status, str) and status else "ignored",
            )
        self._checkpoint = checkpoint
        self._pages, self._passed = pages, rows
        retired = answer.get("retired")
        if type(retired) is int:
            self._retired += retired
        held = answer.get("absent_held")
        if type(held) is int and held > 0:
            named = self._named_held(answer.get("held_partitions"))
            if named:
                self._held_partitions |= named
            else:
                self._absent_held = True

    def _named_held(self, held: object) -> set[str]:
        """The partitions a commit's answer holds, by name; none from a server that judges
        no partition, or that holds the source whole."""
        if not self._partitions or not isinstance(held, list):
            return set()
        return {
            entry["partition"]
            for entry in held
            if isinstance(entry, dict) and isinstance(entry.get("partition"), str)
        }

    async def _page(
        self,
        observations: list[tuple[str, str]],
        checkpoint: str,
        *,
        passed: int = 0,
        ends_page: bool = False,
    ) -> None:
        """Commit `observations`, OBSERVATIONS_PER_COMMIT a commit, and `checkpoint` with
        the last of them: the cursor never passes a removal that was not reported. The
        `passed` rows the listing named up to `checkpoint` count, and with `ends_page` the
        page it ends, once that last commit landed; a page a deadline cut, or whose cursor
        the turn held, counts in neither."""
        while len(observations) > OBSERVATIONS_PER_COMMIT:
            await self._commit(observations=observations[:OBSERVATIONS_PER_COMMIT])
            observations = observations[OBSERVATIONS_PER_COMMIT:]
        await self._commit(
            observations=observations, checkpoint=checkpoint, passed=passed, ends_page=ends_page
        )

    async def _stored(self, ids: list[str] | None = None) -> dict[str, _Copy]:
        """The source's copies by document id: those of the documents `ids`, at most
        STORED_IDS_PER_CALL, or every copy for None. The answer may hold more than was
        asked for. A server that does not read `document_ids` answers a page of every
        copy: at the first copy of a document the call did not name, every copy is
        read, and kept for the rest of the turn. The read of every copy raises `_Spent`
        at the turn's deadline: its length follows what the source holds, and a claim
        that ended inside it would refuse the turn's last commit."""
        if self._whole is not None:
            return self._whole
        named = {} if ids is None else {"document_ids": ids}
        asked = set(ids or ())
        copies: dict[str, _Copy] = {}
        after = ""
        while True:
            if ids is None and self._now() >= self._deadline:
                raise _Spent
            page = await self._exchange(
                self._loom.stored, {**self._scope(), "after": after, **named}
            )
            for item in _read(page, "items", list):
                if not isinstance(item, dict):
                    raise LoomError("UNREADABLE")
                copies[_read(item, "document_id", str)] = _Copy(
                    _read(item, "revision", str),
                    _read(item, "searchable", bool),
                    _read(item, "access_checked_at", str),
                    _read(item, "partition", str),
                )
            if ids is not None and not copies.keys() <= asked:
                return await self._stored()
            following = _read(page, "next", str)
            if not following:
                break
            if following == after:
                raise LoomError("UNREADABLE")
            after = following
        if ids is None:
            self._whole = copies
        return copies

    def _kept(self, page: Page) -> Page:
        """`page` without the documents on the source's exclusion list, listed or
        reported removed."""
        if not self._excluded:
            return page
        return dataclasses.replace(
            page,
            items=[item for item in page.items if item.id not in self._excluded],
            gone=[gone for gone in page.gone if gone not in self._excluded],
        )

    async def _held(self, page: Page) -> dict[str, _Copy]:
        """The source's copies of the documents `page` names, by document id. An id
        the ops refuse has no copy and is not asked for."""
        ids = [
            one
            for one in dict.fromkeys([*(item.id for item in page.items), *page.gone])
            if 0 < len(one) <= _ID_CHARS
        ]
        held: dict[str, _Copy] = {}
        for start in range(0, len(ids), STORED_IDS_PER_CALL):
            held.update(await self._stored(ids[start : start + STORED_IDS_PER_CALL]))
        return held

    async def _sync(self, reader: SourceReader) -> str:
        """List the source, upload what changed and report removals, a commit a page.
        Each page asks for the copies of the documents it names, so a turn's reads
        follow what it lists and not what the source holds. The uploads waiting for a
        batch are sent before each commit. The answer is the last commit's `listing`:
        `complete` when the listing reached its end, `partial` when the turn or the
        reader stopped before it."""
        seen: set[str] = set()
        complete = more = False
        # A removal the reader reports before the harness proved its removals is no
        # evidence.
        gone_is_evidence = self._removes(REMOVAL_EVIDENCE)
        pages = reader.list_since(
            self._checkpoint or None, full=self._full, deadline=self._deadline
        )
        try:
            with self._bound():
                # A page is a step: the first, and each after a page with more.
                self._spaced_from = self.pacer.spaced_s
                await self._step()
                self._paced_from = self._pace_s()
                while True:
                    try:
                        listed = await anext(pages)
                    except StopAsyncIteration:
                        break
                    page = self._kept(listed)
                    if not gone_is_evidence:
                        page = dataclasses.replace(page, gone=[])
                    self._counts["listed"] += len(page.items)
                    if listed.total_estimate is not None:
                        self._estimate = listed.total_estimate
                    complete, more = page.complete, page.more
                    stored = await self._held(page)
                    self._observed = [(gone, "gone") for gone in page.gone if gone in stored]
                    self._page_transient = False
                    # The rows of the page a commit counted, and the listing's position
                    # after the last row of it the turn finished or left out, the page's
                    # start before the first.
                    counted, after = 0, self._checkpoint
                    # A row's place among those listed, excluded ones included, counts the
                    # rows a commit inside the page passes.
                    for place, item in enumerate(listed.items):
                        if item.id in self._excluded:
                            after = item.checkpoint
                            continue
                        seen.add(item.id)
                        # Where the turn ends if it gives up this row's file (`_give_up`).
                        before = after if self._fetched or listed.leg in self._passed_in else None
                        try:
                            kind, moved = await self._document(reader, item, stored.get(item.id))
                        except _GivenUp as given:
                            # Returns only once the file is passed, and counted with the
                            # rows listed before it.
                            await self._give_up(given, item.checkpoint, before, place - counted)
                            self._passed_in.add(listed.leg)
                            counted, kind, moved = place + 1, "", ""
                        if moved:
                            # The document lives at the id it moved to: the absence
                            # check must not report a copy there.
                            seen.add(moved)
                        if kind:
                            self._observed.append((item.id, kind))
                        after = item.checkpoint
                    await self._flush()
                    if self._page_transient and self._hold_left:
                        # The next turn lists the page again, for a document the upstream
                        # may serve by then: its removals are committed, its cursor not.
                        if self._observed:
                            await self._page(self._observed, self._checkpoint)
                        self._cursor_held = True
                        return "partial"
                    await self._page(
                        self._observed,
                        page.checkpoint,
                        passed=len(listed.items) + len(listed.gone) - counted,
                        ends_page=True,
                    )
                    self._observed = []
                    self._moved_on, self._fetched = True, False
                    if more:
                        # Past the last page the deadline cuts only the absence check.
                        if self._now() >= self._deadline:
                            raise _Spent
                        await self._step()
        except _Spent:
            # The page that was cut is listed again by the next turn: its checkpoint is
            # not committed, what its documents showed is. Its uploads are sent, in the
            # time a batching turn keeps for its last batch, but those `_flush` drops at
            # the deadline: a put after a 404, or a call after its first or after one
            # that answered past the deadline.
            with contextlib.suppress(_Spent):
                await self._flush()
            if self._observed:
                await self._page(self._observed, self._checkpoint)
            return "partial"
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()
        if more:
            # The reader stopped at its own bound: the next turn goes on from the cursor.
            return "partial"
        # The last page is committed and no batch is left to send: the absence check,
        # which uploads nothing, reads until the commit reserve, as in a turn of puts.
        self._deadline += self._last_batch_s
        # Absence is evidence only after a full listing that the reader read whole, and
        # that named every document of the scope and at least one. Finding it reads every
        # copy the source holds, once, asks a mover where the documents it stored nothing
        # for live, and asks a reader that confirms absence which of the rest its
        # upstream still holds.
        if self._full and complete and self._binding.selection == "listed" and seen:
            try:
                copies = await self._stored()
                # An excluded document was dropped from the listing, so the listing is
                # no evidence about it.
                # Nor is the access probe, which the server retires itself.
                probe = self._canary["document_id"] if self._canary is not None else None
                unnamed = {
                    held
                    for held in copies
                    if held not in seen and held not in self._excluded and held != probe
                }
                await self._locate(reader, unnamed)
                await self._confirm(unnamed)
                if unnamed and self._absence_retires and self._now() >= self._deadline:
                    raise _Spent  # no time is left to report them
            except _Spent:
                # The listing named every document: end `complete` and wait the interval, as
                # a turn due at once would be cut at the same place; a held retirement stays.
                self._absence_cut = True
                return "complete"
            if not self._absence_retires:
                # A copy the listing did not name stays as it was made: the listing judged
                # every copy only when it named each one.
                self._absence_checked = not unnamed
                return "complete"
            absent = sorted(unnamed)
            # Declared on every commit from here on, the last one included: one commit
            # carries OBSERVATIONS_PER_COMMIT at most and cannot show the turn's size.
            self._counts["absent"] = len(absent)
            if self._partitions:
                self._absent_by_partition = _absent_by_partition(
                    [copies[one].partition for one in absent]
                )
            # The server retires none of a held partition's until a person accepts: each
            # copy is judged as its page is taken, after the commits before it answered.
            reported = (one for one in absent if copies[one].partition not in self._held_partitions)
            while not self._absent_held and (
                batch := list(itertools.islice(reported, OBSERVATIONS_PER_COMMIT))
            ):
                if self._now() >= self._deadline:
                    return "partial"
                await self._commit(
                    listing="complete", observations=[(one, "absent") for one in batch]
                )
            # Each copy the listing did not name is reported, or its retirement held.
            self._absence_checked = True
        return "complete"

    async def _locate(self, reader: SourceReader, unnamed: set[str]) -> None:
        """Drop from `unnamed` each id that a listed document without a put lives at,
        asking the mover about one document at a time: first those `over_cap` or
        `over_budget` stopped, then those the item floor kept out, each until no id is
        left. A move ends where a document is found (`FollowsMoves.moved_to`), so none
        lives at a copy the upstream reports gone: when the kept-out documents outnumber
        the ids, the reader is asked first which ids it reports gone, and only the rest
        are looked for, so a page removed from a source with a window costs one question,
        not one about each document the floor kept out. Raises `_Spent` at the turn's
        deadline: each question is a request to the upstream, at most two for each listed
        document without a put, whatever the turn stores."""
        mover = self._mover
        if mover is None:
            return
        await self._ask_moves(mover, [u for u in self._unlocated if u[1] != _KEPT_OUT], unnamed)
        kept = [u for u in self._unlocated if u[1] == _KEPT_OUT]
        if not kept or not unnamed:
            return
        if len(kept) <= len(unnamed):  # no more questions than asking which ids are gone
            await self._ask_moves(mover, kept, unnamed)
            return
        present = {held for held in sorted(unnamed) if await self._not_gone(reader, held)}
        unfound = set(present)
        await self._ask_moves(mover, kept, unfound)
        unnamed.difference_update(present - unfound)  # the ids a kept-out document was found at

    async def _ask_moves(
        self, mover: FollowsMoves, asked: list[tuple[str, str]], wanted: set[str]
    ) -> None:
        """Drop from `wanted` each id a document of `asked` lives at, asking about one at
        a time until no id is left. A document the limit kept out that lives at such an
        id counts `over_cap_moved`: the copy there stays as it was made."""
        for listed, unsent in asked:
            if not wanted:
                return
            if self._now() >= self._deadline:
                raise _Spent
            await self._step()
            with self._bound():
                try:
                    moved = await mover.locate(listed, deadline=self._deadline)
                except ReaderError as e:
                    if e.code not in ONE_DOCUMENT:
                        raise
                    moved = mover.moved_to(listed)
            if moved in wanted:
                wanted.discard(moved)
                if unsent == "over_cap":
                    self._counts["over_cap_moved"] += 1

    def _pace_s(self) -> float:
        """The bound reader's pace (`sync_types.Paced`), 0 for a reader with none."""
        return self._paced.paced_s() if self._paced is not None else 0.0

    async def _confirm(self, unnamed: set[str]) -> None:
        """Drop from `unnamed` each id the bound reader's upstream still holds, when its
        complete listing may leave out a document that moved while it ran: such a copy
        is not absent. One of the reader's `held_batches` a step, in id order; raises
        `_Spent` at the turn's deadline, as `_locate` does."""
        confirms = self._confirms
        if confirms is None:
            return
        for batch in confirms.held_batches(sorted(unnamed)):
            if self._now() >= self._deadline:
                raise _Spent
            await self._step()
            with self._bound():
                unnamed.difference_update(await confirms.still_held(batch, deadline=self._deadline))

    async def _not_gone(self, reader: SourceReader, document_id: str) -> bool:
        """Whether the upstream may still have the document at `document_id`: its reader
        does not report it gone. One step."""
        if self._now() >= self._deadline:
            raise _Spent
        await self._step()
        with self._bound():
            return await reader.removed(document_id, deadline=self._deadline) != "gone"

    async def _call_step(self) -> None:
        """`_step` for a call the bound reader sends inside a step
        (`sync_types.CallsPerStep`), noting a deadline that cut the step there
        (`_stalled`)."""
        try:
            await self._step()
        except _Spent:
            self._call_cut = True
            raise

    @contextlib.contextmanager
    def _bound(self) -> Iterator[None]:
        """Raise `_Spent` for a reader's `timeout` at or past the turn's deadline once a
        commit of the turn landed: the deadline lands in the request in flight, and that
        is the turn's own time bound. A turn that committed nothing keeps the `timeout`,
        so a request that never answers fails the turn and its source backs off, rather
        than being due again at once to be cut at the same request.

        A reader's `StepSpent` raises `_Spent` whether or not a commit landed: its pace
        left its next request no time and no request is in flight, as when the share has
        no step left. The listing ends `partial`, and the next turn lists the page that
        was cut again from its start. The turn is judged once that page's uploads are
        sent (`_note_rest`, `_stalled`)."""
        try:
            yield
        except StepSpent as e:
            self._cut = (e, self._now() + e.wait_s)
            raise _Spent from e
        except ReaderError as e:
            # A commit that failed ended the turn, so each one counted has landed.
            if e.code == "timeout" and self._seq and self._now() >= self._deadline:
                raise _Spent from e
            raise

    def _note_rest(self) -> None:
        """For a turn its reader's pace cut (`_bound`), once the uploads of the page it
        cut were sent and answered, note until when the profile rests. The reader sends
        nothing after the cut, so its pace is still the one that cut the turn.

        The report names the profile with the time the pace lets the unsent request
        start (`TurnReport.paced_until`), and a worker's claims leave the profile out
        until then (`Resting`), when a turn claimed sooner would spend that wait out of
        time it needs: the turn moved nothing on (`_stalled`), so the next turn sends
        the same requests first, or the wait would leave that turn less than the
        request's timeout. Otherwise the next turn waits out the pace and reads on."""
        if self._cut is None:
            return
        spent, back = self._cut
        if not self._moved_on or spent.wait_s + spent.timeout_s > self._length_s:
            self._paced_until = back

    def _stalled(self) -> bool:
        """Whether a turn that moved nothing on stalled, which then ends `timeout`: the
        source backs off rather than being due again at once to stop at the same place.

        The turn moved its source on once it committed a page or passed a file, or once
        the server stored one of its uploads or answered `unchanged` for a copy the
        source held: the next turn finds that copy current. An `unchanged` answer for a
        document with no copy, as for one the server keeps out, stored nothing.

        Such a turn stalled when its share ran out inside a step its reader had started
        (`_call_step`), as a listing page read in parts, and the share's rate alone, one
        interval for each step since the listing's first, would start the unsent call at
        or past the turn's length: the next turn starts that step again from the same
        checkpoint and stops at the same call. It stalled too when its reader's pace cut
        it (`_bound`) and the pace alone, from the listing's first request, would start
        the unsent request at or past the turn's length: no turn reads further at that
        pace. The pace counts the turn's own requests alone, not those of a turn beside
        it on the same profile. Each rule counts its own intervals alone: what else held
        the listing back (a qualification, a pause or a share of 0 the server answered,
        the other rule's waits, a slow answer, another turn's requests) does not count,
        as a turn without it reads on."""
        if self._moved_on:
            return False
        shared_s = self.pacer.spaced_s - self._spaced_from
        paced_s = self._pace_s() - self._paced_from
        return (self._call_cut and shared_s >= self._length_s) or (
            self._cut is not None and paced_s >= self._length_s
        )

    def _current(self, held: _Copy | None, revision: str, partition: str) -> bool:
        """Whether the copy `held` is the document at `revision` and can be searched,
        with an access list read recently enough on a mirrored turn, and put with
        `partition` to a server that judges partitions: the document is not sent again."""
        return bool(
            held
            and held.searchable
            and revision
            and held.revision == revision
            and not self._list_due(held)
            and not self._partition_moved(held, partition)
        )

    def _partition_moved(self, held: _Copy, partition: str) -> bool:
        """Whether the copy `held` was put with another partition than `partition`, to a
        server that judges partitions."""
        return self._partitions and held.partition != _partition(partition)

    def _list_due(self, held: _Copy) -> bool:
        """Whether a mirrored turn reads the list of the copy `held` again: it is older
        than half the turn's bound, by the wall clock, or has no time it was read, and
        the reader's revision does not name when it was read."""
        if not self._mirrored or not self._refresh_after_s:
            return False
        at = _epoch(held.access_checked_at)
        return at is None or self._wall() - at >= self._refresh_after_s

    def _for_list(self, held: _Copy | None, revision: str) -> bool:
        """Whether an upload at `revision` sends its copy `held` again for its list
        alone: the copy can be searched and holds the content `revision` names, the whole
        revision unless the bound reader's revision carries the list, whose content part
        names it then (`RevisionCarriesAccess`). An empty revision names no content, so a
        copy at one is sent for its text at every turn. While its list is due the worker
        cannot tell a list sent again from a changed text and takes the upload for the
        list, which lets at most one upload a due list pass the turn's bound."""
        if held is None or not held.searchable:
            return False
        listed, stored = revision, held.revision
        if self._carries is not None:
            listed, stored = map(self._carries.content_revision, (listed, stored))
        if not listed:
            return not stored and self._list_due(held)
        return listed == stored

    def _count_unsent(self, held: _Copy | None) -> str:
        """Count a document whose stored copy is `held` when the turn sends it no put:
        none after `over_budget`, and none to a new address after `over_cap`. It is
        counted under the answer that stopped it, which is the answer; '' when the turn
        sends the put."""
        if self._over_budget:
            unsent = "over_budget"
        elif held is None and self._at_cap:
            unsent = "over_cap"
        else:
            return ""
        self._counts[unsent] += 1
        return unsent

    async def _document(
        self, reader: SourceReader, item: Listed, held: _Copy | None
    ) -> tuple[str, str]:
        """Sync one listed document, whose stored copy is `held`. The answer is the
        observation the copy earned before any upload, '' for none: `gone` when the
        reader's removal check says so or the document moved to an excluded id, or
        `denied`; and the id the reader found the document moved to, else ''. The
        listed copy of a document uploaded at the id it moved to is settled by that
        upload's answer (`_moved`), by put or in a batch."""
        counts = self._counts
        if self._current(held, self._revision(item.revision), item.partition):
            counts["unchanged"] += 1
            return "", ""
        if held is None and _before(item.modified_at, self._floor):
            # The server would store nothing of it. It stays among the listed ids, so the
            # absence check reports no copy of it, and a mover is asked where it lives as
            # for a document the turn sends no put.
            self._kept_out += 1
            if self._mover is not None:
                self._unlocated.append((item.id, _KEPT_OUT))
            return "", ""
        if held is None and (unsent := self._count_unsent(None)):
            # Nothing to compare or retire, and its put would not be sent. A mover's
            # document may live at another id, which a full listing asks for if a copy
            # there is unnamed.
            if self._mover is not None:
                self._unlocated.append((item.id, unsent))
            return "", ""
        if self._puts >= self._limits.documents_per_turn and self._pending:
            # The bound counts what the server answered: a mirrored refresh spends none
            # of it, as when it went by put.
            await self._flush()
        if self._puts >= self._limits.documents_per_turn or self._now() >= self._deadline:
            raise _Spent
        await self._step()
        self._fetched = True
        try:
            document = await reader.fetch(item.id, deadline=self._deadline)
        except ReaderError as e:
            transient = e.code in TRANSIENT
            if (
                not (transient or e.code in ONE_DOCUMENT)
                # The turn's own time bound, not the document's (`_bound`): the deadline,
                # or a pace that left the reader's next request no time before it.
                or (e.code == "timeout" and self._now() >= self._deadline)
                or isinstance(e, StepSpent)
            ):
                raise
            self._transient_run = self._transient_run + 1 if transient else 0
            # A fetch that failed after the document moved still names where it lives
            # now, so the absence check keeps a copy there.
            moved = (self._mover.moved_to(item.id) if self._mover is not None else None) or ""
            if e.code in _HELD_BACK:
                # The copy it holds stays as it is.
                counts[e.code] += 1
                return "", moved
            if e.code == "profile_refused":
                # Nothing of the record leaves: the copy it holds stays as it is.
                self._profile_refused += 1
                return "", moved
            if e.code in _SHAPE_CODES and not self._composes.get(self._thread_type, False):
                # A server that composes no record of the reader's shape takes no reason of
                # one either.
                counts["withheld_n1"] += 1
                return "", moved
            # A follow-up's failure says nothing of the document itself.
            own = not e.follow_up
            if held and own and e.code in _ASKS_REMOVED and self._removes(REMOVAL_EVIDENCE):
                # A fetch that found nothing fails as any unreadable answer does; only
                # the reader's own removal check says the document is gone. A reader
                # that steps for each of its calls steps for the check's first itself.
                if not isinstance(reader, CallsPerStep):
                    await self._step()
                if await reader.removed(item.id, deadline=self._deadline) == "gone":
                    return "gone", moved
            self._fail(e.code if own else FOLLOW_UP_FAILED)
            if transient:
                if self._transient_run >= CONSECUTIVE_TRANSIENT_MAX:
                    raise  # an outage: the turn ends, the page uncommitted
                self._page_transient = True
            return ("denied" if held and own and e.code == "denied" else ""), moved
        self._transient_run = 0
        if self._profiled is not None:
            if document.fields_digest != self._profiled.fields_digest:
                self._profile_refused += 1
                return "", ""
            document = dataclasses.replace(document, revision=self._revision(document.revision))
        self._dropped.update(dict(document.dropped))
        at_listed_id = document.original is not None or document.id == item.id
        if held is None and at_listed_id and _before(document.modified_at, self._floor):
            # The server judges the fetched time, which the listing may not give: it stores
            # nothing before the window of a document or file it holds nowhere, so its put
            # would be answered `unchanged` at every turn: a call wasted, and for a text on
            # a namespace turn one of the turn's uploads.
            self._kept_out += 1
            return "", ""
        if document.original is not None:
            # A file is put at the id it was listed at: a reader of files follows no move.
            await self._original(reader, document, held)
            return "", ""
        if document.id == item.id:
            await self._put(document, held)
            return "", ""
        # The upstream moved the document to another id. Its upload is compared with the
        # copy at that id, never the one at the listed id, so an unchanged page is not
        # sent again each turn. Once the moved one is held the listed copy is retired:
        # the upstream's own answer is that the document lives elsewhere. When a person
        # excluded the id it moved to, nothing is uploaded and the listed copy is
        # retired at once: the document stays out where it lives now.
        if document.id in self._excluded:
            return ("gone" if held else ""), document.id
        at_moved = None
        if 0 < len(document.id) <= _ID_CHARS:
            at_moved = (await self._stored([document.id])).get(document.id)
        if held is None and at_moved is None and _before(document.modified_at, self._floor):
            # The server stores nothing before the window of a document it holds nowhere.
            self._kept_out += 1
            return "", document.id
        # The put names the listed copy, which holds the document for the window.
        await self._put(document, at_moved, retires=item.id if held else "")
        return "", document.id

    async def _put(self, document: SyncDocument, held: _Copy | None, retires: str = "") -> None:
        """Upload `document`, whose stored copy is `held`, unless that copy is current
        or the turn sends no such put: by put, or in the next batch. `retires` is the
        listed id of a document the upstream moved to `document.id` (`_Upload`), which
        the upload names as `moved_from`: while the source holds a copy there, the
        server's first-run window does not keep the document out."""
        counts = self._counts
        if self._current(held, document.revision, document.partition):
            counts["unchanged"] += 1
            self._moved(retires, "unchanged")
            return
        if (document.access is not None and not self._lists) or not self._composes.get(
            document.mime_type, True
        ):
            counts["withheld_n1"] += 1
            return
        if document.mime_type == email_thread.MEDIA_TYPE and (
            document.mailbox not in self._admitted
        ):
            counts[email_thread.MAILBOX_REFUSED] += 1
            return
        if document.mime_type == email_thread.MEDIA_TYPE and self._mail_terms and self._mirrored:
            # Every thread of a mailbox is read by its delegates or members, as this turn
            # listed them. A mailbox whose listing was not complete sends none of its
            # threads: its report says so, and the server stores none of them.
            access = self._mailbox_access(document.mailbox)
            if access is None:
                counts[email_thread.MEMBERS_UNKNOWN] += 1
                return
            document = dataclasses.replace(document, access=access)
        if unsent := self._count_unsent(held):
            self._moved(retires, unsent)
            return
        try:
            entry = text_put(
                document,
                with_access=self._mirrored and self._lists,
                with_dates=self._dates,
                with_partition=self._partitions,
            )
        except UnicodeError:  # text that is not UTF-8 is no document
            self._fail(INVALID_TEXT)
            return
        if retires:
            entry["moved_from"] = retires
        most = self._limits.max_put_bytes
        # The put's JSON, which only a batch's bound and a channel's cap are measured on.
        measured = self._batching or most is not None
        size = len(json.dumps({**self._scope(), **entry})) if measured else 0
        if most is not None and size > most:
            counts["too_large"] += 1
            return
        if not await self._backend.still_bound(self._binding):
            raise ReaderError("reconnect_required")
        self._puts += 1
        refresh = self._for_list(held, document.revision)
        unread = (document.links_invalid, document.facets_invalid)
        one = _Upload(entry, size, retires, refresh, held is not None, unread)
        if not self._batching:
            await self._put_one(one)
            return
        await self._queue(one)
        if held is None:
            # The answer to the turn's first upload to an id with no copy says whether
            # the namespace is over its budget, and the answer to its first past the
            # room the claim named whether the source is at its cap. Either stops such
            # uploads before their fetch (`_count_unsent`), so neither waits for the page.
            self._new_queued += 1
            if self._new_queued in (1, self._room + 1):
                await self._flush()

    async def _put_one(self, one: _Upload) -> None:
        """Send `one` by put and count its answer."""
        try:
            # No rate-limit answer rides on a put (`_exchange`): where `_put` measured
            # the put's JSON against a bound, it measured the document alone.
            answer = await self._exchange(self._loom.put, {**self._scope(), **one.entry})
        except LoomError as e:
            if not self._count_refused(e):
                raise
            return
        self._settle(answer.get("status"), one, answer)

    async def _queue(self, one: _Upload) -> None:
        """Hold `one` for the next batch. The batch is sent first when `one` would pass
        its byte bound or carries a document it holds, since a call names a document
        once, and once it holds `batch_entries` uploads or BATCH_THREADS threads."""
        document_id = one.entry["document_id"]
        if self._pending and (
            self._pending_bytes + one.size > self._batch_bytes or document_id in self._pending_ids
        ):
            await self._flush()
            if not self._batching:  # the server does not serve batches
                await self._put_one(one)
                return
        self._pending.append(one)
        self._pending_ids.add(document_id)
        self._pending_bytes += one.size
        self._pending_threads += one.entry.get("mime_type") in _THREAD_TYPES
        if (
            len(self._pending) >= self._limits.batch_entries
            or self._pending_threads >= BATCH_THREADS
        ):
            await self._flush()

    async def _flush(self) -> None:
        """Send the uploads waiting for a batch, in order, each call under the next key,
        and count each entry's answer as a put's. A call refused whole for its size or
        an entry's field is sent again in halves until the entry at fault goes alone and
        is counted as its put would be; so is what an answer left after `BATCH_SPLIT`,
        and when a one-entry call after a `BATCH_SPLIT` is refused for itself the rest
        go whole. An entry answered `failed` for itself is counted (`_settle_batch`). A
        server that read the claim's `batch_past_refusals` answers past it, so the call
        goes on. One that stops the call there, attempting nothing after it (a server
        without the word, or a refusal of its write's own checks), has the rest go in
        the next call: whole after the flush's first such stop, and after a later one
        half of what its call left, each call answered whole then letting the next take
        twice as many. A call whose last entry was refused left nothing to send again,
        so it counts as answered whole. Such a server decides every entry of a call
        before it answers the first that fails, so a run of n such entries sent whole
        again after each would cost it n(n+1)/2 decisions; this way a flush costs it a
        few times its uploads, in up to about four times as many calls as such entries.
        A call the server deferred past its unfurl deadline answers `not_attempted` from
        an entry on, first in the call or after one not failed for itself: the rest go
        in the next call, at its size. An entry answered `failed` with a wait, for a
        dependency that cannot answer now, is waited for once a flush when the wait ends
        by the turn's deadline, and a second wait, or one past the deadline, ends the
        turn as a rate limit does. A call after the flush's first, and any call once one
        of the turn answered past the deadline, starts before the deadline: past it, the
        time left is that of one call, and `_Spent` drops the rest and the page is read
        again. A server that does not serve the op takes these uploads, and the turn's
        later ones, by put, as the put lane sends them: none past the turn's deadline."""
        pending = self._pending
        self._pending, self._pending_ids, self._pending_bytes = [], set(), 0
        self._pending_threads = 0
        take, waited, calls = len(pending), False, 0
        # Whether a call of the flush stopped at an entry failed for itself; whether
        # `take` doubles after a call answered whole: once a later such stop halved it,
        # and not after a halving, whose parts follow at the size that fit; and whether
        # the last halving was for a `BATCH_SPLIT`, after which a one-entry call refused
        # for itself sends the rest whole. False after a 413 or 422 halving, where the
        # entry at fault is still ahead, and still set once the entry a `BATCH_SPLIT` left
        # alone is stored.
        stopped_alone = grows = batch_split = False
        while pending:
            if (calls or self._answered_late) and self._now() >= self._deadline:
                raise _Spent
            calls += 1
            batch = pending[:take]
            self._batches += 1
            try:
                answer = await self._loom.put_batch(
                    {**self._scope(), "entries": [one.entry for one in batch]},
                    key=f"{self._key_prefix}:{self._batches}",
                )
            except OpsUnavailable:  # a replica of an older build answered
                self._batching = False
                for one in pending:
                    if self._now() >= self._deadline:
                        raise _Spent from None
                    await self._put_one(one)
                return
            except LoomError as e:
                if e.code not in _BATCH_REFUSED:
                    raise
                if len(batch) > 1:
                    take, grows, batch_split = (len(batch) + 1) // 2, False, False
                else:
                    self._count_refused(e)  # each code of _BATCH_REFUSED is counted
                    del pending[0]
                    take = len(pending)
                continue
            finally:
                self._answered_late = self._answered_late or self._now() >= self._deadline
            results = _read(answer, "results", list)
            done = self._settle_batch(batch, results)
            del pending[:done]
            if done == len(batch):
                if grows:
                    take = min(2 * take, len(pending))
                elif batch_split and len(batch) == 1 and _alone(results[0]):
                    # A one-entry call after a `BATCH_SPLIT` refused for itself: the rest
                    # go whole, as after one refused whole.
                    take, batch_split = len(pending), False
                continue  # after a halving the next part follows at the same size
            if results[done].get("status") == "not_attempted":
                if not (done and _alone(results[done - 1])):
                    # The server deferred the rest: the call's unfurl deadline ended
                    # before the entry at `done` could fetch its pages, or an email
                    # thread's later part could, whose earlier parts it kept. A call sent
                    # again unfurls under a deadline of its own, so the rest go in the
                    # next call, at the size this one took.
                    continue
                # The server stopped the call at an entry failed for itself.
                if stopped_alone:
                    take, grows = max(1, (len(batch) - done) // 2), True
                else:
                    take = len(pending)
                stopped_alone = True
                continue
            failed = results[done]
            error, wait = answered_error(failed.get("error_code")), failed.get("retry_after_s")
            if error.code == _BATCH_SPLIT and len(batch) > 1:
                take, grows, batch_split = (len(batch) - done + 1) // 2, False, True
            elif type(error) is LoomError and type(wait) is int and wait > 0:
                # A dependency of the write cannot answer now. A wait that ends past the
                # deadline would leave the call after it less than the time kept for the
                # last batch, and the claim could end before its write.
                if waited or wait > MAX_RATE_WAIT_S or self._now() + wait > self._deadline:
                    raise RateLimited(error.code, wait)
                waited = True
                await self._sleep(wait)
            else:
                raise error

    def _settle_batch(self, batch: list[_Upload], results: list[Any]) -> int:
        """Settle the uploads of `batch` that `results`, a put_batch answer's, answered
        before its first entry that was not attempted or failed for another reason than
        its own document: their number. An entry answered `failed` for its own document
        (`_alone`) is counted failed under its code, as its put's refusal would be, and
        is not sent again in the turn."""
        if len(results) != len(batch):
            raise LoomError("UNREADABLE")
        done = 0
        for one, result in zip(batch, results, strict=True):
            status = result.get("status") if isinstance(result, dict) else None
            if code := _alone(result):
                self._fail(code)
            elif status in ("failed", "not_attempted"):
                break
            else:
                self._settle(status, one, result)
            done += 1
        return done

    def _settle(self, status: Any, one: _Upload, answer: dict[str, Any]) -> None:
        """Count `status`, what the server answered for `one`, put alone or in a batch,
        with the declared links and facet values the reader could not read and those
        `answer` says the server did not keep or the copy's derive did not store, and
        settle the copy it retires (`_moved`)."""
        counts = self._counts
        if status == issue_thread.INVALID_FORMAT:
            self._fail(issue_thread.INVALID_FORMAT)
        else:
            self._count_put(status, _PUT_COUNTED)
        for name, unread in zip(("links_invalid", "facets_invalid"), one.unread, strict=True):
            counts[name] += unread + _answered(answer.get(name))
        for name in ("links_capped", "facets_dropped"):
            counts[name] += _answered(answer.get(name))
        refused = answer.get("links_refused")
        if isinstance(refused, dict):
            # The server's own reasons, which its commit takes back as they are.
            for reason, n in refused.items():
                if isinstance(reason, str) and (n := _answered(n)):
                    self._links_refused[reason] += n
        if self._mirrored and (status == "unchanged" or (one.refresh and status == "stored")):
            # A mirrored turn sends each document whose list is due: the turn's deadline
            # bounds those, and its uploads count only what changed. A put writes such a
            # list to the copy alone and answers `unchanged`; a batch writes the copy
            # whole and answers `stored`.
            self._puts -= 1
        if status == "stored" or (status == "unchanged" and one.held):
            # An `unchanged` answer for a document with no copy stored nothing, as for one
            # the server keeps out: the next turn sends it again.
            self._moved_on = True
        self._moved(one.retires, status)

    def _moved(self, retires: str, status: str) -> None:
        """Settle the copy at `retires`, the listed id of a document the upstream moved,
        by `status`, the outcome of the document's upload at its new id: once the source
        holds the document there, the copy is reported gone with the page; when the
        limit kept the move out, the copy stays as it was made."""
        if not retires:
            return
        if status in _PUT_HELD:
            self._observed.append((retires, "gone"))
        elif status == "over_cap":
            self._counts["over_cap_moved"] += 1

    def _declared_contract(self) -> dict[str, Any]:
        """The contract the last commit declares: the spec's, without `terms.outside_bodies`
        unless the server lists `mail_terms`, since a server of the release before refuses
        the whole commit for a key its terms do not know. Left out, the server reads the
        terms as not saying, and stores no outside sender's body."""
        contract = dict(self._contract or {})
        terms = contract.get("terms")
        if not self._mail_terms and isinstance(terms, dict) and "outside_bodies" in terms:
            contract["terms"] = {k: v for k, v in terms.items() if k != "outside_bodies"}
        return contract

    def _mailbox_access(self, mailbox: str) -> SyncAccess | None:
        """The list a mirrored source's thread of `mailbox` is put with: the mailbox's
        delegates or members as this turn's complete listing found them; None when the
        listing was not complete, and the thread is not sent."""
        members = (self._members or {}).get(mailbox)
        if members is None:
            return None
        return SyncAccess(emails=members, checked_at=self._members_read_at)

    def _count_put(self, status: object, counted: frozenset[str]) -> None:
        """Count a put's answer `status`: `stored`, or one of `counted`, each a count of
        its name. Any other answer is no put's."""
        counts = self._counts
        if status == "stored":
            counts["uploaded"] += 1
        elif isinstance(status, str) and status in counted:
            counts[status] += 1
            self._at_cap = self._at_cap or status == "over_cap"
            self._over_budget = self._over_budget or status == "over_budget"
        else:
            raise LoomError("UNREADABLE")

    def _count_refused(self, e: LoomError) -> bool:
        """Count a put the server refused for the one document it carries, or the upload
        of a file: True when it was counted and the turn goes on. Any other refusal, such
        as a server busy for now (`OVERLOADED`), ends the turn at the document."""
        if e.code == _PUT_TOO_LARGE:
            self._counts["too_large"] += 1
        elif e.code in _ONE_PUT:
            self._fail(e.code.lower())
        else:
            return False
        return True

    async def _original(
        self, reader: SourceReader, document: SyncDocument, held: _Copy | None
    ) -> None:
        """Put the file `document` names, whose stored copy is `held`. The first put
        names the file without its bytes; the server's answer is counted, and only
        `upload_required` reads the file from the store, uploads it under the claim and
        puts it with the upload's id. Only a put that stored the copy, or sent the file to
        its transcription, spends one of the turn's uploads: the turn's deadline bounds the
        rest, so a run of files that store nothing never stops the turn short of the files
        listed after them. The read and the upload end ORIGINAL_RESERVE_S before the
        turn's deadline, which bounds the put that follows. A file this turn has no time
        left for at ORIGINAL_MIN_BYTES_PER_S is not read, and one read slower than that is
        cut at that end: the turn gives either up as `too_large` (`_give_up`). A read the
        store fails for now (`TRANSIENT`) costs the file's row, and
        CONSECUTIVE_TRANSIENT_MAX of them in a row end the turn."""
        original = document.original
        assert original is not None  # the caller's test
        assert isinstance(reader, OriginalReader)  # a reader that names a file opens it
        counts = self._counts
        if not self._originals or (document.access is not None and not self._lists):
            counts["withheld_n1"] += 1
            return
        counts[_media_count(original.media_type)] += 1
        if self._current(held, document.revision, document.partition):
            counts["unchanged"] += 1
            return
        if self._count_unsent(held):
            return
        if not await self._backend.still_bound(self._binding):
            raise ReaderError("reconnect_required")
        with_access = self._mirrored and self._lists
        arguments = {
            **self._scope(),
            **original_put(
                document,
                with_access=with_access,
                with_dates=self._dates,
                with_partition=self._partitions,
            ),
        }
        if await self._put_original(arguments, held) != "upload_required":
            return
        need = original.size_bytes / ORIGINAL_MIN_BYTES_PER_S + ORIGINAL_RESERVE_S
        if self._deadline - self._now() < need:
            if self._length_s < need:
                counts["too_large"] += 1  # no turn of this length carries it
                return
            raise _GivenUp("too_large", _Spent())
        # When the read and the upload end, on `now`'s clock and on the running loop's:
        # the put after them keeps ORIGINAL_RESERVE_S.
        cut = self._deadline - ORIGINAL_RESERVE_S
        until = asyncio.get_running_loop().time() + cut - self._now()
        binding = self._binding
        # Any outcome of this read but a failure for now ends the run of such reads.
        failed_reads, self._failed_reads = self._failed_reads, 0
        try:
            async with (
                asyncio.timeout_at(until),
                reader.open_original(original, deadline=until) as body,
            ):
                uploaded = await self._loom.upload(
                    namespace=binding.namespace,
                    source=binding.name,
                    claim=self._claim,
                    filename=original.filename,
                    content_type=original.media_type,
                    sha256=original.content_sha256,
                    size=original.size_bytes,
                    chunks=body,
                )
        except ObjectMissing:
            counts["object_missing"] += 1
            return
        except ObjectMismatch:
            counts["object_mismatch"] += 1
            return
        except SignatureRefused:
            # A wrong secret, or a key whose path the store writes otherwise (`_give_up`).
            raise _GivenUp("object_refused", ReaderError("reconnect_required")) from None
        except ObjectRefused:
            counts["object_refused"] += 1
            return
        except TimeoutError:
            raise _GivenUp("too_large", _Spent()) from None
        except ReaderError as e:
            # The reader's own deadline is the cut: a timeout before it is the store's.
            if e.code == "timeout" and self._now() >= cut:
                raise _GivenUp("too_large", _Spent()) from None
            if e.code not in TRANSIENT:
                raise
            # The store failed the read for now, as a 5xx or a dropped connection may
            # for one object at every read: the read costs its row as a fetch that
            # fails so does (`_document`), and such reads in a row end the turn.
            self._failed_reads = failed_reads + 1
            self._fail(e.code)
            if self._failed_reads >= CONSECUTIVE_TRANSIENT_MAX:
                raise  # an outage of the store: the turn ends, the page uncommitted
            self._page_transient = True
            return
        except LoomError as e:
            if e.code == _UPLOAD_MISMATCH:
                counts["object_mismatch"] += 1
            elif not self._count_refused(e):
                raise
            return
        upload_id = _read(uploaded, "upload_id", str)
        if not upload_id:
            raise LoomError("UNREADABLE")
        arguments["upload_id"] = upload_id
        # The put extracts the file before it answers: it takes the rest of the turn at
        # most, a wait the server asks for included, so the claim outlasts it.
        timeout_s = min(ORIGINAL_TIMEOUT_S, self._deadline - self._now())
        answer = await self._put_original(arguments, held, timeout_s=timeout_s)
        if answer == "upload_required":
            # The upload was gone before the put read it: the next listing sends it again.
            counts["failed"] += 1

    async def _give_up(
        self, given: _GivenUp, checkpoint: str, before: str | None, rows: int
    ) -> None:
        """Pass a file the turn gave up (`_GivenUp`), or end the turn at it by raising
        `given.ended`. `checkpoint` is the listing's position after the file, `before` the
        position after the row listed before it, None when the turn fetched no row of the
        page before the file (`_fetched`) and passed no file of the page's leg
        (`_passed_in`), and `rows` the rows of the page listed before the file that no
        commit counted yet.

        A turn that fetched a row of the page before the file, or passed a file of the
        page's leg earlier, commits `before` and ends, so the next turn lists from right
        before the file and fetches none of those rows again. Any other turn passes the
        file: it counts `given.count`, commits the position after it and goes on. Ending
        there would start the next turn where this one's page did, and that turn would
        reach the file past what the reader lists first at each turn, as the table
        reader's listing by change before each walk page fetches the rows written since
        and names the newest again: every turn would end at the file and stall every row
        after it. A file the turn has no time left for is passed so too, counted
        `too_large` although a turn with nothing to read before it could carry it, and
        read again at the next listing that names it. A turn passes one file of each leg
        at most (`Page.leg`) and ends at the next one it gives up there, as at each file
        when no extractor answers or the secret is wrong. A pass in one leg does not end
        the turn in another: the listing by change names its newest row again at each
        turn, and a file of that row which every turn passes would otherwise end every
        turn at the file the walk gives up next.

        Without a position after the file the turn ends where it is: committing '' would
        start the listing over, and meet the file again. On a page whose cursor the turn
        may keep for a document that failed for now (`_sync`), either position would pass
        that document too: whatever `given.ended` is, the turn ends `partial` at the file
        and says it kept the cursor, so the server starts the next one after its short
        wait. Once the claim allows no more such turns, the turn commits the position
        before the file."""
        if not checkpoint:
            raise given.ended
        if self._page_transient and self._hold_left:
            self._cursor_held = True
            raise _Spent
        await self._flush()
        if before is not None:
            if before != self._checkpoint or self._observed:
                await self._page(self._observed, before, passed=rows)
                self._observed = []
            raise given.ended
        self._counts[given.count] += 1
        await self._page(self._observed, checkpoint, passed=rows + 1)
        self._observed = []
        self._moved_on = True

    async def _put_original(
        self, arguments: dict[str, Any], held: _Copy | None, *, timeout_s: float | None = None
    ) -> str:
        """Send one put of a file whose stored copy is `held`, and count its answer, but
        `upload_required`, which the caller acts on; '' for a put the server refused for
        this one document. A put answered `stored`, or one that names an upload answered
        `queued`, spends one of the turn's uploads. `extractor_unavailable` ends the turn
        at the file, as a server busy for now does. When the put that names the upload
        gets that answer, `_give_up` may pass the file instead."""
        sent = "upload_id" in arguments
        send = functools.partial(self._loom.put, timeout_s=timeout_s)
        try:
            answer = await self._exchange(send, arguments)
        except LoomError as e:
            if not self._count_refused(e):
                raise
            return ""
        status = answer.get("status")
        if status == "upload_required":
            return "upload_required"
        if status == "extractor_unavailable":
            # No extractor answered, which may pass: a turn that went on would upload
            # each file after it for nothing and commit the cursor past rows an
            # incremental listing does not name again. Only the put that names the
            # upload carries a file the extractor may never finish (`_give_up`).
            if sent:
                raise _GivenUp("failed", LoomError(_NO_EXTRACTOR))
            raise LoomError(_NO_EXTRACTOR)
        self._count_put(status, _ORIGINAL_COUNTED)
        spent = status == "stored" or (sent and status == "queued")
        if spent:
            # The next turn sends neither file again: a copy at its revision is not put,
            # and a file still in transcription is answered without a read.
            self._puts += 1
        if spent or (status == "unchanged" and held is not None):
            # An `unchanged` answer for a held copy writes it at the put's revision, so
            # the next turn finds it current; one for a file with no copy stored nothing.
            self._moved_on = True
        return str(status)


def _answered(count: object) -> int:
    """A count a put's answer holds: a whole number above 0, else 0."""
    return count if type(count) is int and count > 0 else 0


def _alone(result: object) -> str:
    """The code, in lower case, of a batch entry answered `failed` for its own document
    (`_ONE_PUT`), which the turn counts failed and does not send again; '' for any other
    answer."""
    if not isinstance(result, dict) or result.get("status") != "failed":
        return ""
    code = answered_error(result.get("error_code")).code
    return code.lower() if code in _ONE_PUT else ""


def _media_count(media_type: str) -> str:
    """The count a file of `media_type` is one of."""
    return _MEDIA_COUNTS.get(media_type.partition("/")[0], "objects_document")


def _declared(
    arguments: dict[str, Any],
    document: SyncDocument,
    *,
    with_access: bool,
    with_dates: bool,
    with_partition: bool,
) -> dict[str, Any]:
    """`arguments` with what `document` declares beside its content, whatever it carries:
    with `with_dates` its creation time and author when it has them, with
    `with_partition` its partition when it names one, its links and facets when it has
    any, what it declares it was produced from when it declares it, and with
    `with_access` its access list when it has one."""
    if with_dates and document.created_at and len(document.created_at) <= _TIME_CHARS:
        arguments["created_at"] = document.created_at
    if with_dates and document.author:
        arguments["source_author"] = document.author[:_AUTHOR_CHARS]
    if with_partition and (partition := _partition(document.partition)):
        arguments["partition"] = partition
    if document.entry_links:
        arguments["links"] = [dict(link) for link in document.entry_links]
    if document.entry_facets:
        arguments["facets"] = {name: list(values) for name, values in document.entry_facets.items()}
    if document.labels is not None:
        arguments["labels"] = list(document.labels)
    if document.derived_from_run:
        arguments["derived_from_run"] = document.derived_from_run
    access = document.access
    if with_access and access is not None:
        arguments["access"] = {
            "emails": list(access.emails),
            "groups": list(access.groups),
            "domains": list(access.domains),
            "anyone": access.anyone,
            "checked_at": access.checked_at,
        }
    return arguments


def text_put(
    document: SyncDocument, *, with_access: bool, with_dates: bool, with_partition: bool = False
) -> dict[str, Any]:
    """The put op's arguments for `document`, less the turn's own: its text and what
    describes it, then what it declares (`_declared`). The keys keep their order: the
    put's body is their JSON."""
    text = document.text.encode()
    payload, encoding = document.text, "identity"
    if len(text) > GZIP_ABOVE_BYTES:
        payload = base64.b64encode(gzip.compress(text, mtime=0)).decode("ascii")
        encoding = "gzip"
    arguments: dict[str, Any] = {
        "document_id": document.id,
        "revision": document.revision,
        "text_sha256": hashlib.sha256(text).hexdigest(),
        "title": document.title[:_TITLE_CHARS],
        # A value over the op's bound is left out: the op would refuse the document.
        "source_link": document.link if len(document.link) <= _LINK_CHARS else "",
        "mime_type": document.mime_type,
        "modified_at": document.modified_at if len(document.modified_at) <= _TIME_CHARS else "",
        "tags": list(document.tags),
        "payload": payload,
        "payload_encoding": encoding,
    }
    return _declared(
        arguments,
        document,
        with_access=with_access,
        with_dates=with_dates,
        with_partition=with_partition,
    )


def original_put(
    document: SyncDocument, *, with_access: bool, with_dates: bool, with_partition: bool = False
) -> dict[str, Any]:
    """The put op's arguments for the file `document` names, less the turn's own and the
    upload's id: what describes it, what its row states of the file, each value a
    recording has only when the row gives it, then what it declares (`_declared`)."""
    original = document.original
    assert original is not None  # the caller's test
    arguments: dict[str, Any] = {
        "document_id": document.id,
        "revision": document.revision,
        "title": document.title[:_TITLE_CHARS],
        # A value over the op's bound is left out: the op would refuse the document.
        "source_link": document.link if len(document.link) <= _LINK_CHARS else "",
        "modified_at": document.modified_at if len(document.modified_at) <= _TIME_CHARS else "",
        "tags": list(document.tags),
        "payload_kind": "original",
        "filename": original.filename,
        "media_type": original.media_type,
        "content_sha256": original.content_sha256,
        "size_bytes": original.size_bytes,
    }
    if original.started_at and len(original.started_at) <= _TIME_CHARS:
        arguments["started_at"] = original.started_at
    if original.recording_link and len(original.recording_link) <= _LINK_CHARS:
        arguments["recording_link"] = original.recording_link
    if original.participants:
        arguments["participants"] = [
            {"name": name, "email": email} for name, email in original.participants
        ]
    return _declared(
        arguments,
        document,
        with_access=with_access,
        with_dates=with_dates,
        with_partition=with_partition,
    )


async def _identity_turn(
    loom: LoomOps,
    backend: ReadsIdentities,
    claimed: dict[str, Any],
    limits: SyncLimits,
    now: Callable[[], float],
    pacer: Pacer,
) -> TurnReport:
    try:
        turn = _IdentityTurn(loom, backend, claimed, limits, now, pacer)
    except LoomError as e:
        _log_claim_failed(e.code, now())  # a claim answer this build does not read
        return TurnReport("stopped")
    report = await turn.run()
    log.info(
        "identity turn: source=%r outcome=%s error=%s counts=%s",
        turn.source,
        report.outcome,
        report.error,
        report.counts,
    )
    return report


def _addresses(values: Iterable[str], most: int) -> list[str]:
    """The first `most` distinct of `values` an address may be: an empty one, or one
    longer than an email, is left out."""
    kept = dict.fromkeys(one for one in values if one and len(one) <= _EMAIL_MAX)
    return list(kept)[:most]


def _user(user: IdentityUser) -> dict[str, Any] | None:
    """`user` as a put carries it, with its other addresses and a deactivation only when
    the reader gives them; None for one whose id the op does not take."""
    if not user.id or len(user.id) > _ID_MAX:
        return None
    email = user.email if len(user.email) <= _EMAIL_MAX else ""
    sent: dict[str, Any] = {
        "id": user.id,
        "name": user.name[:_NAME_MAX],
        "email": email,
        "email_verified": bool(email) and user.email_verified,
    }
    if others := _addresses(user.emails, EMAILS_PER_USER):
        sent["emails"] = others
    if not user.active:
        sent["active"] = False
    return sent


def _group(group: IdentityGroup) -> dict[str, Any] | None:
    """`group` as a put carries it, sent incomplete with no member and no held group when
    it has more members or held groups than one group carries; None for one whose id the
    op does not take. A member longer than an email is left out: it is no reader's
    address; a held group whose id the op does not take is left out, as that group is.
    Its display name, addresses and held groups are sent only when the reader gives
    them."""
    if not group.id or len(group.id) > _GROUP_ID_MAX:
        return None
    members = [one for one in group.members if len(one) <= _EMAIL_MAX]
    held = list(dict.fromkeys(g for g in group.member_groups if g and len(g) <= _GROUP_ID_MAX))
    whole = (
        group.complete and len(members) <= MEMBERS_PER_GROUP and len(held) <= HELD_GROUPS_PER_GROUP
    )
    sent: dict[str, Any] = {
        "id": group.id,
        "members": members if whole else [],
        "complete": whole,
    }
    if name := group.display_name[:_NAME_MAX]:
        sent["display_name"] = name
    if addresses := _addresses(group.emails, EMAILS_PER_GROUP):
        sent["emails"] = addresses
    if whole and held:
        sent["member_groups"] = held
    return sent


def _narrowed(row: dict[str, Any]) -> dict[str, Any]:
    """`row` without what makes a user's or a group's row long: its other addresses, and a
    group's members and held groups, which leaves the group incomplete: it admits nobody.
    Each only narrows who the row admits."""
    out = {key: value for key, value in row.items() if key not in ("emails", "member_groups")}
    if "members" in out:
        out.update(members=[], complete=False)
    return out


def _size(row: dict[str, Any]) -> int:
    """The bytes `row` adds to a put's JSON, with the separator before it. ASCII escapes
    make it no shorter than the row's UTF-8."""
    return len(json.dumps(row)) + 2


class _IdentityTurn(_Paced):
    """One claimed identity turn: the source's users and groups read page by page, each
    upstream page a step of the turn's share, and sent in puts of at most the op's
    bounds and the channel's bytes, the last with `done`."""

    def __init__(
        self,
        loom: LoomOps,
        backend: ReadsIdentities,
        claimed: dict[str, Any],
        limits: SyncLimits,
        now: Callable[[], float],
        pacer: Pacer,
    ) -> None:
        source = _read(claimed, "source", dict)
        self._loom, self._backend, self._now = loom, backend, now
        self._claim = _read(claimed, "claim", str)
        self._binding = _binding_of(loom, source)
        self.source = f"{self._binding.namespace}/{self._binding.name}"
        self._deadline = now() + _read(claimed, "turn_ends_in_s", int) - IDENTITY_RESERVE_S
        self._seq = 0
        self._users: list[dict[str, Any]] = []
        self._groups: list[dict[str, Any]] = []
        self._members = self._held_groups = self._bytes = 0
        self._most = (
            IDENTITY_PUT_BYTES
            if limits.max_put_bytes is None
            else min(IDENTITY_PUT_BYTES, limits.max_put_bytes)
        )
        # The bytes of users and groups one put carries.
        self._room = self._most - _IDENTITY_FRAME_BYTES
        self._counts = {"users": 0, "groups": 0}
        self.pacer = pacer
        pacer.take(claimed, features=_features(claimed))

    async def run(self) -> TurnReport:
        complete, error = False, ""
        try:
            if self._most < IDENTITY_PUT_MIN_BYTES:
                log.warning(
                    "identity turn: source=%r the channel takes puts of %d bytes, under the "
                    "%d a turn needs; it ends before it reads",
                    self.source,
                    self._most,
                    IDENTITY_PUT_MIN_BYTES,
                )
                error = _PUT_TOO_SHORT
            elif (reader := await self._backend.identity_reader(self._binding)) is None:
                error = NO_IDENTITY_READER
            else:
                async for page in self._pages(reader):
                    await self._add(page)
                complete = True
        except ClaimLost:
            return TurnReport("lost", counts=dict(self._counts))
        except OpsUnavailable:
            return TurnReport("stopped", counts=dict(self._counts))
        except (_Spent, RateLimited):
            error = "rate_limited"
        except ReaderError as e:
            error = e.code if e.code in _TURN_ERRORS else "protocol"
            if e.observation is not None:
                self.pacer.report(e.observation)
        except LoomError as e:
            # The identity status says only `failed`: the log names the code, a fixed one.
            log.warning("identity turn failed: source=%r code=%s", self.source, e.code)
            error = "internal"
        try:
            await self._put(done=True, complete=complete and not error, error=error)
        except ClaimLost:
            return TurnReport("lost", counts=dict(self._counts))
        except LoomError as e:
            log.warning("identity turn not committed: source=%r code=%s", self.source, e.code)
            return TurnReport("stopped", counts=dict(self._counts))
        return TurnReport("done", error=error, counts=dict(self._counts))

    async def _pages(self, reader: IdentityReader) -> AsyncIterator[IdentityPage]:
        """The reader's pages, each read once the turn's share allows one more step."""
        pages = reader.identities(deadline=self._deadline)
        while True:
            await self._step()
            try:
                page = await anext(pages)
            except StopAsyncIteration:
                return
            yield page

    async def _renew_due(self) -> None:
        """A renewal due while pages are held rides their put."""
        if self._users or self._groups:
            await self._put()
        else:
            await self._renew()

    async def _add(self, page: IdentityPage) -> None:
        """Hold the page's users and groups, sending what is held first whenever one more
        would pass a put's bounds."""
        for user in page.users:
            if (fitted := self._fitted(_user(user))) is None:
                continue
            sent, size = fitted
            if len(self._users) >= USERS_PER_PUT or self._bytes + size > self._room:
                await self._put()
            self._users.append(sent)
            self._bytes += size
        for group in page.groups:
            if (fitted := self._fitted(_group(group))) is None:
                continue
            sent, size = fitted
            members, holds = len(sent["members"]), len(sent.get("member_groups", ()))
            if (
                len(self._groups) >= GROUPS_PER_PUT
                or self._members + members > MEMBERS_PER_PUT
                or self._held_groups + holds > HELD_GROUPS_PER_PUT
                or self._bytes + size > self._room
            ):
                await self._put()
            self._groups.append(sent)
            self._members += members
            self._held_groups += holds
            self._bytes += size

    def _fitted(self, row: dict[str, Any] | None) -> tuple[dict[str, Any], int] | None:
        """`row` and its bytes as a put alone carries it, narrowed (`_narrowed`) when it is
        longer; a narrowed row always fits (`IDENTITY_PUT_MIN_BYTES`)."""
        if row is None:
            return None
        if (size := _size(row)) > self._room:
            row = _narrowed(row)
            size = _size(row)
        return row, size

    async def _put(self, *, done: bool = False, complete: bool = False, error: str = "") -> None:
        """Send what is held as the turn's next page."""
        self._seq += 1
        arguments = {
            **self._scope(),
            "seq": self._seq,
            "users": self._users,
            "groups": self._groups,
            "done": done,
            "complete": complete,
            "error": error,
        }
        await self._exchange(self._loom.put_identities, arguments, answers=True)
        self._counts["users"] += len(self._users)
        self._counts["groups"] += len(self._groups)
        self._users, self._groups = [], []
        self._members = self._held_groups = self._bytes = 0
