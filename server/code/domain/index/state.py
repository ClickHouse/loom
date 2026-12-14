"""A namespace's `loom.code_index_state` rows, keyed by `state_key`."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, TypedDict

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

# The state key of an entry's bootstrap stage, whose detail is JSON.
STAGE_KEY = "bootstrap_stage"
# The state row a repair writes after it rewrites the name table at a fixed commit.
NAME_TABLE_KEY = "name_table"
# The state row a repair writes only when it ran to its end with no failed file: its
# value is the commit it repaired and its detail the paths it reached. An aborted repair
# still records `NAME_TABLE_KEY` (the state generation moves with the rows it wrote) but
# never this.
REPAIR_DONE_KEY = "repair_done"
# The most paths one `repair_done` row names. Its detail lists the files the repair
# covered, newest repair last, so the row stays a few tens of KiB; past the bound the oldest
# are dropped, and a path left out is never settled by it (the pair stays unstable until a
# repair names it again or a new commit lands).
# not a setting: it bounds the size of a stored state row that every build reads
REPAIR_COVER_MAX = 500
# A file whose compiler-tier document the tier's last delta for it skipped (it failed
# to parse or convert) keeps the rows of an earlier state: `scip_stale:<tier>:<path>`
# holds that delta's commit, under the tier that applied it whatever the path's suffix,
# until a later delta of that tier applies or deletes the file and empties it once the
# whole apply has landed, applies at a commit that holds no file at the path
# (`_gone_at`), or applies once the entry no longer keeps the path (its scope or
# exclude globs changed). A build that writes no marks never empties one, and lists them in its
# whole-namespace state reads.
# `scip_stale_paths` reads these rows by key; the whole-namespace reads leave them out.
SCIP_STALE_PREFIX = "scip_stale:"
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


def repair_cover(detail: str) -> dict[str, int]:
    """path -> the ns clock at which a repair that named it finished, from the detail of a
    `repair_done` row; {} for a detail that is empty, unparsable or another shape (a row
    written without paths covers nothing)."""
    try:
        runs = json.loads(detail)["runs"] if detail else []
        out: dict[str, int] = {}
        for stamp, paths in runs:
            for path in paths:
                out[str(path)] = max(out.get(str(path), 0), int(stamp))
        return out
    except (ValueError, TypeError, KeyError):
        return {}


def repair_cover_detail(prior: str, paths: list[str], stamp_ns: int) -> str:
    """The detail of a `repair_done` row that adds a repair of `paths`, finished at
    `stamp_ns`, to the repairs `prior` already names at the same commit. A path keeps the
    stamp of the newest repair that named it: the read settles a tombstone only when its
    own path's stamp is past it. Past `REPAIR_COVER_MAX` the oldest paths go first, and a
    single repair longer than the bound keeps the first `REPAIR_COVER_MAX` of its paths in
    order."""
    fresh = sorted(set(paths))[:REPAIR_COVER_MAX]
    again = set(fresh)
    runs: list[list[Any]] = []
    try:
        for stamp, held in json.loads(prior)["runs"] if prior else []:
            kept = [str(p) for p in held if str(p) not in again]
            if kept:
                runs.append([int(stamp), kept])
    except (ValueError, TypeError, KeyError):
        runs = []
    runs.append([stamp_ns, fresh])
    over = sum(len(r[1]) for r in runs) - REPAIR_COVER_MAX
    while over > 0 and runs:
        cut = min(over, len(runs[0][1]))
        runs[0][1] = runs[0][1][cut:]
        over -= cut
        if not runs[0][1]:
            runs.pop(0)
    return json.dumps({"runs": runs}, separators=(",", ":"))


def shown_detail(key: str, detail: str) -> str:
    """State row `key`'s detail as `code.index_status` and `code.repos` return it to a
    viewer. The bootstrap stage's `{"reason": ...}` keeps a reason only in a shape the
    mirror job writes (`shown_clone_reason`); a tier's `base unknown` detail drops the
    harness output after it, which names this host's paths. Any other detail is as
    stored."""
    if detail.startswith(_BASE_UNKNOWN):
        return _BASE_UNKNOWN
    if key != STAGE_KEY or not detail.startswith("{"):
        return detail
    try:
        parsed = json.loads(detail)
    except ValueError:
        return detail
    if not isinstance(parsed, dict) or "reason" not in parsed:
        return detail
    shown = shown_clone_reason(str(parsed["reason"]))
    if shown == parsed["reason"]:
        return detail
    return json.dumps({**parsed, "reason": shown})


def shown_clone_reason(reason: str) -> str:
    """A failed clone's reason kept only in a shape the mirror job writes: the exit,
    the timeout, the sandbox refusal, a git proxy refusal (Loom's own, or the proxy's
    with its status) or `clone failed: <kind>`. Anything else (git's stderr, an
    OSError's path, a sandbox's message) can name this host's paths or another org's
    remote: it reads as CLONE_FAILED."""
    if reason in (CLONE_TIMED_OUT, CLONE_FAILED, SANDBOX_REQUIRED_REFUSAL, *GIT_PROXY_REFUSALS):
        return reason
    if _CLONE_EXIT_RE.fullmatch(reason) or _CLONE_PROXY_REFUSED_RE.fullmatch(reason):
        return reason
    if reason.startswith(_CLONE_OSERROR):
        kind = reason.removeprefix(_CLONE_OSERROR)
        return reason if kind and stored_caller_text(kind) == kind else CLONE_FAILED
    return CLONE_FAILED
