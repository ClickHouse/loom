"""A namespace's `loom.code_index_state` rows, keyed by `state_key`."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime
from typing import TypedDict

from pydantic import TypeAdapter

from server.code.domain.extract.extractor_stamp import LANGUAGE_FAMILIES, STAGES
from server.code.domain.index.remote import without_user_info
from server.core.datetimes import as_aware_utc
from server.core.errors import stored_caller_text


class StateEntry(TypedDict, total=False):
    """One state key's value, its free-form detail and when it was written.
    Readers `.get` each field: a missing key reads as unset."""

    value: str
    detail: str
    updated_at: datetime
    version: int  # the row's version (ClickHouse's clock in ns): set by the reads that need it


# state_key -> entry: what `CodeRepo.all_state` reads for one namespace.
IndexState = dict[str, StateEntry]


def written_at(entry: StateEntry | None) -> int:
    """When `entry` was written, as Unix seconds (its `updated_at`, naive UTC) on the
    clock of the server process that wrote it, the clock that also stamps
    `code_files.created_at`; 0 for no entry."""
    at = as_aware_utc((entry or {}).get("updated_at"))
    return int(at.timestamp()) if at else 0


# The state key of an entry's bootstrap stage, whose detail is JSON.
STAGE_KEY = "bootstrap_stage"
# The state key of the remote an entry's mirror was cloned from (`gitrepo.shown_remote`).
REMOTE_KEY = "repo_remote"
# The state row a repair writes after it rewrites the name table at a fixed commit.
NAME_TABLE_KEY = "name_table"
# Count the records owed after writes, queued files and unfinished reverse lookups, and mark
# a lap that re-derives every file's edges.
DEPENDENTS_OWED_KEY = "dependents_owed"
DEPENDENTS_PENDING_KEY = "dependents_pending"
DEPENDENTS_SCANS_KEY = "dependents_scans"
DEPENDENTS_REDERIVE_KEY = "dependents_rederive"
REPAIR_KEYS = (
    DEPENDENTS_OWED_KEY,
    DEPENDENTS_PENDING_KEY,
    DEPENDENTS_SCANS_KEY,
    DEPENDENTS_REDERIVE_KEY,
)
# Where a namespace's calibration took its probes: `namespace`, or, for the fixed
# corpus, the chunk-stage stamp (`extractor_stamp_chunk`) its chunks were at then.
CALIBRATION_SOURCE_KEY = "calibration_source"
# A file whose compiler-tier document the tier's last delta for it skipped (it failed
# to parse or convert) keeps the rows of an earlier state: `scip_stale:<tier>:<path>`
# holds that delta's commit, under the tier that applied it whatever the path's suffix,
# until a later delta of that tier applies or deletes the file and empties it once the
# whole apply has landed, applies at a commit that holds no file at the path
# (`_gone_at`), or applies once the entry no longer keeps the path (its scope or
# exclude globs changed). The Go tier marks a changed file of a module it moved past
# without building it the same way, and every file of it with rows in a full run or when
# the window changed the module's own `go.mod` or `go.sum`, holding `unbuilt:` and the
# base of that run, in place of a revision mark (below), which a later run from that base
# that builds the module also empties, or turns into its target's revision mark when the
# file's row holds bytes the target lacks (`scip_go_delta`), and an uploaded Go batch
# marks, at its commit, a changed file it does not hold (`scip_apply`), as a native Go
# delta does a changed file with rows that its module's build leaves out (in a full run,
# each file with rows it leaves out), listed as one of its skipped documents. A build that
# writes no marks never empties one, and lists them in its whole-namespace state reads.
# A build also marks a file it applied, and one whose row its watermark's move reads
# current, when the file's fast-tier row was indexed at a commit the build's commit does
# not contain and holds other bytes, or, for an uploaded batch on a host that cannot read
# its commit in the entry's mirror, at any other commit: the mark holds `REVISION_MARK`
# and the build's commit (`scip_delta.uncovered_of`), and a later move empties it once
# the row holds the bytes of that commit (`end_tied_marks`). An uploaded batch that fails
# after its apply began, its move not landed, marks each file its delta names at its
# commit the same way as a skipped document (`scip_apply._keep_stale`), and one whose
# parts or record expired before its move has each file of its tier with a row written
# since it began marked so (`entry_lock.mark_unmoved_rows`).
# `scip_stale_paths` reads these rows by key; the whole-namespace reads leave them out.
SCIP_STALE_PREFIX = "scip_stale:"
REVISION_MARK = "revision:"
# A mark an uploaded batch whose base is not its tier's watermark's commit writes for each
# file of its tier with compiler rows that it does not list and that a build input the
# window between changed can reach, or for every such file where no mirror here can read
# that window: it holds this and the window, `<from>..<to>`, and the
# batch of that window ends it for each file it does not name, but for the Go tier; a later
# unbuilt window that reaches the file marks it at its batch's commit instead
# (`scip_delta.window_unbuilt`, `mark_window_unbuilt`, `end_window_marks`).
WINDOW_MARK = "window:"
# `<prefix><tier>:<path>` holds the commit of the last build that deleted the file, or
# compiled it to a document with no symbol or edge once its held edges settled and its
# calls on declaration lines dropped, whether the file held rows or not, a late batch's
# only where no later build's stands: a late batch of an earlier commit reads it as that
# build's (`scip_delta._written_past`). The whole-namespace reads leave these rows out too.
SCIP_DROPPED_PREFIX = "scip_dropped:"
# not a setting: a read's buffer of the paths to mark; any page marks the same files
MARKS_PAGE = 50_000
# The last shipment applied to an entry another Loom instance indexes: value = the batch
# id, detail = JSON of what the shipment was (`commit`, `base`, `complete`,
# `remote_head`, `ahead`, `paths`, `build`, `applied_at`). Its row's version is when it
# was applied, on ClickHouse's clock.
SHIPMENT_KEY = "index_shipment"
# The first-parent chain that shipment's header carried, from which the head's history
# bound is resolved: value = the shipment's commit, detail = `chain_detail`. The batch
# that holds the header expires and a state row does not, so the bound of a head that
# ships nothing for longer than that is still resolved from this row.
SHIPMENT_CHAIN_KEY = "index_shipment_chain"
# What that detail holds: (sha, committer time in unix seconds), the head first.
_CHAIN = TypeAdapter(list[tuple[str, int]])
# The row-shaping settings the indexer built the entry's rows with (a header's
# `settings`), recorded by its last complete snapshot beside its extractor stamps: value =
# the settings as canonical JSON. A delta applies only at these and at those stamps.
SHIPMENT_SETTINGS_KEY = "index_shipment_settings"
# The extractor stamps the indexer built the entry's rows at, per ingest stage and per
# language family (a header's `stage_stamps` and `language_stamps`), recorded whole by its
# last complete snapshot: value = `{"stages": ..., "languages": ...}` as canonical JSON. A
# delta applies only at these, so the stages and families a build knows decide nothing.
# They say what the rows are at while the combined stamp is the apply's (`stamps_shipped`).
SHIPMENT_STAMPS_KEY = "index_shipment_stamps"
# The shipment whose apply began and has not reached its end: it is being applied, or
# its apply ended early (it failed, its entry went, its batch or parts expired) and the
# rounds it applied are in the index under a head it did not move. Value = the batch id,
# detail = the batch's commit; value '' when there is none.
SHIPMENT_UNFINISHED_KEY = "index_shipment_unfinished"
# A failed clone's reasons, as the mirror job writes them into the bootstrap stage's
# `{"reason": ...}` detail; `code.repos` and `code.index_status` show only these, and
# `CLONE_FAILED` for a reason in no shape the job writes.
CLONE_TIMED_OUT = "clone timed out; retrying next pass"
CLONE_FAILED = "git clone failed"
SANDBOX_REQUIRED_REFUSAL = (
    "repository job refused: LOOM_CODE_SANDBOX_REQUIRED is set and the sandbox "
    "cannot run here (the 'sandbox probe failed' warning says why)"
)
# Why a network git job did not run while LOOM_CODE_GIT_PROXY_URL is set
# (`server.code.app.index.git_proxy`): git then connects through that proxy or not at
# all. Fixed sentences that name settings, never their values or a host path.
GIT_PROXY_REFUSAL = "repository job refused: LOOM_CODE_GIT_PROXY_URL is set and "
GIT_PROXY_TOKEN_REFUSAL = (
    GIT_PROXY_REFUSAL + "the file LOOM_CODE_GIT_PROXY_TOKEN_FILE names cannot be read or "
    "holds no token"
)
GIT_PROXY_IDENTITY_REFUSAL = (
    GIT_PROXY_REFUSAL + "neither the repository entry (git_proxy_identity) nor "
    "LOOM_CODE_GIT_PROXY_IDENTITY names the identity to present"
)
GIT_PROXY_REMOTE_REFUSAL = (
    GIT_PROXY_REFUSAL + "the remote is not an https URL, the only kind that proxy carries"
)
GIT_PROXY_SANDBOX_REFUSAL = (
    GIT_PROXY_REFUSAL + "this host runs repository jobs in the sandbox, whose network "
    "does not go through that proxy"
)
GIT_PROXY_REFUSALS = (
    GIT_PROXY_TOKEN_REFUSAL,
    GIT_PROXY_IDENTITY_REFUSAL,
    GIT_PROXY_REMOTE_REFUSAL,
    GIT_PROXY_SANDBOX_REFUSAL,
)
# Why a network repository job did not run as a plain process (no sandbox here) while
# outbound_hosts_mode is enforce: no egress proxy sees its connections, so its remote's
# host is checked before it starts, with the host of the operator's git proxy when git
# connects through one, and a job that names no remote (a dependency download, a
# submodule update) has no host to check. Fixed sentences that name no host:
# a clone's stage, a fetch's error and a tier's record show them to the entry's viewers,
# and Health names the host to a platform admin.
EGRESS_REFUSAL = "repository job refused: outbound_hosts_mode is enforce and "
EGRESS_REMOTE_REFUSAL = EGRESS_REFUSAL + "the remote's host is not on the outbound host allowlist"
EGRESS_PROXY_REFUSAL = EGRESS_REFUSAL + "the git proxy's host is not on the outbound host allowlist"
UNCHECKED_NETWORK_REFUSAL = (
    EGRESS_REFUSAL + "without the sandbox the hosts of a network job that names no remote "
    "cannot be checked"
)
EGRESS_REFUSALS = (EGRESS_REMOTE_REFUSAL, EGRESS_PROXY_REFUSAL, UNCHECKED_NETWORK_REFUSAL)
# Why a git job did not run for an entry's remote: a job starts for a network remote
# `parse_remote` takes, the one `code.repo.add` stores, and for no other. A fixed
# sentence with no part of the remote: a clone's stage, a fetch's error and a tier's
# record show it.
UNREAD_REMOTE_REFUSAL = (
    "repository job refused: the entry's remote is not a path on the server or a remote "
    "code.repo.add takes"
)
# What a clone and the `ls-remote` before an add say when that proxy itself refused
# git's connection, followed by the status it answered: they show a fixed reason, never
# git's own words, and a refusal that read `exit 128` would name no cause.
GIT_PROXY_REFUSED = "the operator's git proxy (LOOM_CODE_GIT_PROXY_URL) refused the connection"
_CLONE_PROXY_REFUSED_RE = re.compile(
    rf"git clone failed: {re.escape(GIT_PROXY_REFUSED)} \(\d{{3}}\)"
)
_CLONE_EXIT_RE = re.compile(r"git clone failed \(exit -?\d+\)")
_CLONE_OSERROR = "clone failed: "
# A tier's detail after its base commit could not be read; anything after it is the
# harness's output, which names checkout paths on this host.
_BASE_UNKNOWN = "base unknown"


def shipment_unfinished(state: IndexState, *, external: bool) -> bool:
    """Whether the entry's state names a shipment whose apply has written to the index
    and has not reached its end (`SHIPMENT_UNFINISHED_KEY`). Rows of that shipment's
    commit are then live while `git_head` still names the commit before, so the index is
    not the one the head describes.

    Only an entry another Loom instance indexes (`external`) applies shipments. A row
    left on an entry this deployment indexes itself (one that turned local while a
    shipment was half applied) is inert: its own passes make its index."""
    return external and bool((state.get(SHIPMENT_UNFINISHED_KEY) or {}).get("value"))


def _stamp_detail(state: IndexState) -> dict[str, object]:
    """The combined extractor stamp's detail; empty when it is no JSON object."""
    try:
        detail = json.loads(str((state.get("extractor_stamp") or {}).get("detail") or "{}"))
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def heal_recorded(state: IndexState) -> bool:
    """Whether the combined extractor stamp's detail names a heal `target`: a re-extraction
    a pass of this deployment began over the entry's rows and has not finished."""
    return bool(_stamp_detail(state).get("target"))


def stamps_shipped(state: IndexState) -> bool:
    """Whether the combined extractor stamp is the one a complete snapshot's apply recorded:
    its detail carries the apply's `shipment` mark, written after the whole maps
    (`SHIPMENT_STAMPS_KEY`). A pass of this deployment that records stamps replaces the
    detail, and the maps then no longer say what the rows are at."""
    return _stamp_detail(state).get("shipment") is True


def shipped_stage_converged(state: IndexState, stage: str) -> bool:
    """Whether an entry another Loom instance indexes has converged on `stage`: its rows
    are never of two extractors, so they have whenever the stage's stamp in
    `shipped_stamps` is set and no heal is recorded, whatever stages and stamps this
    deployment runs."""
    stages, _ = shipped_stamps(state)
    return bool(stages.get(stage)) and not heal_recorded(state)


def chain_detail(chain: Sequence[tuple[str, int]]) -> str:
    """A `SHIPMENT_CHAIN_KEY` row's detail: the head's first-parent commits as compact
    JSON, a list of `[sha, committer time in unix seconds]` pairs with the head first;
    `[]` for a shipment that carried none."""
    return _CHAIN.dump_json(list(chain)).decode()


def chain_of(detail: str) -> list[tuple[str, int]]:
    """The chain a `SHIPMENT_CHAIN_KEY` row's detail holds; empty for a detail that is
    not what `chain_detail` writes."""
    try:
        return _CHAIN.validate_json(detail, strict=True)
    except ValueError:
        return []


def _recorded_object(state: IndexState, key: str) -> dict[str, object]:
    """The JSON object state row `key` holds; empty when there is none."""
    try:
        held = json.loads(str((state.get(key) or {}).get("value") or "{}"))
    except ValueError:
        return {}
    return held if isinstance(held, dict) else {}


def _texts(held: object) -> dict[str, str]:
    return {str(k): str(v) for k, v in held.items()} if isinstance(held, dict) else {}


def recorded_settings(state: IndexState) -> dict[str, str]:
    """The row-shaping settings `SHIPMENT_SETTINGS_KEY` records; empty when none are, when
    the row is not what the apply writes, and once a pass of this deployment recorded
    stamps after the snapshot that wrote it (`stamps_shipped`), as for `shipped_stamps`."""
    if not stamps_shipped(state):
        return {}
    return _texts(_recorded_object(state, SHIPMENT_SETTINGS_KEY))


_STAGE_ROW = "extractor_stamp_"
_LANGUAGE_ROW = "extractor_stamp_lang_"


def stage_stamp_key(stage: str) -> str:
    """The state row that holds the extractor stamp of ingest stage `stage`."""
    return _STAGE_ROW + stage


def language_stamp_key(family: str) -> str:
    """The state row that holds the extractor stamp of language family `family`."""
    return _LANGUAGE_ROW + family


def stamps_held(state: IndexState) -> tuple[list[str], list[str]]:
    """The stages and the language families `state` holds a stamp of, whichever build
    wrote it. No stage name holds `_` (`PathsHeader`), so a family's row is never a stage's."""
    held = [k for k, row in state.items() if k.startswith(_STAGE_ROW) and row.get("value")]
    families = [k.removeprefix(_LANGUAGE_ROW) for k in held if k.startswith(_LANGUAGE_ROW)]
    stages = [k.removeprefix(_STAGE_ROW) for k in held if not k.startswith(_LANGUAGE_ROW)]
    return stages, families


def shipped_stamps(state: IndexState) -> tuple[dict[str, str], dict[str, str]]:
    """The stage and the language stamps the rows of an entry another Loom instance indexes
    are at: the maps its last complete snapshot recorded (`SHIPMENT_STAMPS_KEY`), whatever
    stages and families this build runs. Before any, and once a pass of this deployment
    recorded stamps after it (the entry was indexed here while it was local;
    `stamps_shipped`), the stamp rows of this build's stages and families."""
    if stamps_shipped(state):
        held = _recorded_object(state, SHIPMENT_STAMPS_KEY)
        return _texts(held.get("stages")), _texts(held.get("languages"))

    def value(key: str) -> str:
        return str((state.get(key) or {}).get("value") or "")

    return (
        {s: value(stage_stamp_key(s)) for s in STAGES},
        {f: value(language_stamp_key(f)) for f in LANGUAGE_FAMILIES},
    )


def shown_value(key: str, value: str) -> str:
    """State row `key`'s value as `code.index_status` returns it to a viewer and
    `loom code stats` prints it. The entry's remote (`REMOTE_KEY`) is shown without the
    user info of its URL (`without_user_info`), which can be a credential: a row keeps
    the remote an older build stored for an entry that is not read with one
    (`repos._credential_in_remote`), and that check reads https and ssh URLs alone. Any
    other value is as stored."""
    return without_user_info(value) if key == REMOTE_KEY else value


def shown_detail(key: str, detail: str) -> str:
    """State row `key`'s detail as `code.index_status` and `code.repos` return it to a
    viewer. The bootstrap stage's `{"reason": ...}` keeps a reason only in a shape the
    mirror job writes (`shown_clone_reason`), and its `{"remote": ...}`, which the
    `cloning` stage holds, is shown as `shown_value` shows the entry's remote; a tier's
    `base unknown` detail drops the harness output after it, which names this host's
    paths; a shipment's chain (`SHIPMENT_CHAIN_KEY`) is the apply's own record, up to
    200 commits, and is not shown. Pending reverse lookups show when the backlog
    began. Any other detail is as stored."""
    if key == DEPENDENTS_SCANS_KEY:
        try:
            data = json.loads(detail)
        except ValueError:
            return ""
        since = data.get("since") if isinstance(data, dict) else None
        return json.dumps({"since": since}) if isinstance(since, int) else ""
    if key == SHIPMENT_CHAIN_KEY:
        return ""
    if detail.startswith(_BASE_UNKNOWN):
        return _BASE_UNKNOWN
    if key != STAGE_KEY or not detail.startswith("{"):
        return detail
    try:
        parsed = json.loads(detail)
    except ValueError:
        return detail
    if not isinstance(parsed, dict):
        return detail
    shown = dict(parsed)
    if "reason" in parsed:
        shown["reason"] = shown_clone_reason(str(parsed["reason"]))
    if isinstance(parsed.get("remote"), str):
        shown["remote"] = shown_value(REMOTE_KEY, parsed["remote"])
    return detail if shown == parsed else json.dumps(shown)


def shown_clone_reason(reason: str) -> str:
    """A failed clone's reason kept only in a shape the mirror job writes: the exit,
    the timeout, the sandbox refusal, the outbound host refusal, the refusal of the
    entry's remote, a git proxy refusal (Loom's own, or the proxy's with its status) or
    `clone failed: <kind>`. Anything else (git's stderr, an OSError's path, a sandbox's
    message) can name this host's paths or another org's remote: it reads as
    CLONE_FAILED."""
    fixed = (CLONE_TIMED_OUT, CLONE_FAILED, SANDBOX_REQUIRED_REFUSAL, UNREAD_REMOTE_REFUSAL)
    if reason in (*fixed, *GIT_PROXY_REFUSALS, *EGRESS_REFUSALS):
        return reason
    if _CLONE_EXIT_RE.fullmatch(reason) or _CLONE_PROXY_REFUSED_RE.fullmatch(reason):
        return reason
    if reason.startswith(_CLONE_OSERROR):
        kind = reason.removeprefix(_CLONE_OSERROR)
        return reason if kind and stored_caller_text(kind) == kind else CLONE_FAILED
    return CLONE_FAILED
