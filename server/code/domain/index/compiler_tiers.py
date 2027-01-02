"""The compiler tiers a repository's status reports.

Each compiler-tier producer keeps its own watermark in `code_index_state`
(`watermark_key_for`: scip-clang advances `scip_commit`,
scip-typescript `scip_commit_ts`, scip-go `scip_commit_go`, scip-python
`scip_commit_py`, scip-java `scip_commit_jvm`). Reading the C++ and
Python keys by name would make a TypeScript or Go repository report a tier it does not
run and hide the one it does. This table is the one place that says, per producer, which
key to read, what to call it and which workers move it; the status handler and the UI's
Health tab read it.
"""

from __future__ import annotations

import json
import re
import string
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.code.domain.index.state import IndexState
from server.core.past_time import CLOCK_MARGIN_S

# The JVM producers: `scip-jvm` (the harness) and scip-java, alone or before a
# version (`scip-java 0.10`, `scip-java@0.10`), never a name that only starts so
# (`scip-javascript`).
_JVM_PRODUCER = re.compile(r"(?:jvm|scip-jvm|scip-java)(?:[ @/]|$)")
# a full commit id, as the mirror's reads take one (`gitrepo.missing_commits`)
_FULL_ID = re.compile(r"[0-9a-f]{40}")


def watermark_key_for(producer: str) -> str:
    """scip_commit stays the C++ key (freshness gauge + delta worker read
    it); every other producer advances its own — see the comment at the call
    site for why sharing one key regresses windows."""
    low = producer.lower()
    if "python" in low:
        return "scip_commit_py"
    if "typescript" in low:
        return "scip_commit_ts"
    if low in ("go", "scip-go") or low.startswith("scip-go"):
        return "scip_commit_go"
    if _JVM_PRODUCER.match(low):
        return "scip_commit_jvm"
    return "scip_commit"


def applying_key(watermark: str) -> str:
    """The state key naming the uploaded batch whose apply began writing the compiler rows
    of `watermark`'s tier, written before its first row (`scip_apply._apply_held`), or the
    native pass that did (`PASS_APPLY`, `entry_lock.name_pass_apply`). While that batch is
    pending, its rows may stand under a watermark that does not vouch for them, and a
    native pass builds nothing past it (`entry_lock.BatchPending`)."""
    return f"{watermark}_applying"


# What a native pass writes under its tier's `applying_key`, before the commit it applies:
# no batch ID, a UUID, starts so.
PASS_APPLY = "pass:"


class MovedAttempt(NamedTuple):
    """An attempt of an uploaded batch whose move a tier's watermark records
    (`moved_attempt_of`): the batch's ID, the digest of the parts it applied, the version
    its rows are read from (`moved_since_of`) and the commit it moved the watermark to."""

    batch_id: str
    digest: str
    since: int
    commit: str


def named_detail(
    commit: str, uploaded: datetime | None, digest: str = "", over: MovedAttempt | None = None
) -> str:
    """The detail a batch writes beside its ID under its tier's `applying_key`: the commit
    it applies, when its first part arrived (`created_at`, naive UTC), in nanoseconds,
    which every row of every attempt of it follows, one that named itself again after a
    later batch replaced the key included (`entry_lock.named_batch`), and the digest of
    its parts (`scip_jobs.parts_digest`), which an upload may replace while the batch is
    pending: an attempt of other parts under the same ID is another batch's. A native
    pass names no parts. `over` is the attempt whose record in the watermark the move of
    this apply takes, kept here until the move accounts for it (`entry_lock.replaced`)."""
    at = 0 if uploaded is None else int(uploaded.replace(tzinfo=UTC).timestamp()) * 10**9
    held: dict[str, object] = {"commit": commit, "uploaded": at}
    if digest:
        held["digest"] = digest
    if over is not None:
        held["over"] = over._asdict()
    return json.dumps(held, separators=(",", ":"))


def _json_object(detail: object) -> dict[str, Any]:
    """`detail` read as a JSON object; empty for any other text."""
    try:
        held = json.loads(str(detail or ""))
    except ValueError:
        return {}
    return held if isinstance(held, dict) else {}


def named_detail_of(detail: object) -> tuple[str, int, str]:
    """The commit, the upload's nanoseconds and the parts' digest `named_detail` wrote;
    "", 0 and "" for a detail it did not write."""
    held = _json_object(detail)
    return (
        str(held.get("commit") or ""),
        int(held.get("uploaded") or 0),
        str(held.get("digest") or ""),
    )


def cleared_detail(reason: str, over: MovedAttempt | None) -> str:
    """The detail a clear writes beside a tier's empty watermark (`entry_lock.clear_watermark`):
    its `reason`, with `over`, the attempt whose record the clear takes, kept there until the
    tier's next move accounts for it (`moved_attempt_of`). The reason alone for none."""
    if over is None:
        return reason
    return json.dumps({"cleared": reason, "over": over._asdict()}, separators=(",", ":"))


def named_over_of(detail: object) -> MovedAttempt | None:
    """The attempt `named_detail` or `cleared_detail` kept as `over`; None for a detail that
    holds none. A field a later release adds to it is left unread."""
    held = _json_object(detail).get("over")
    if not isinstance(held, dict):
        return None
    batch_id, digest, commit = (str(held.get(k) or "") for k in ("batch_id", "digest", "commit"))
    return MovedAttempt(batch_id, digest, int(held.get("since") or 0), commit)


def moved_detail(
    batch_id: str,
    digest: str,
    past: str = "",
    *,
    base: str = "",
    past_base: str = "",
    since: int = 0,
) -> str:
    """The detail a move writes beside its commit in its tier's watermark. A native pass's
    names the apply its claim named (`PASS_APPLY` and the commit) as `batch_id`, with no
    digest and no other field (`entry_lock.pass_move_detail`, `pass_moved`). A batch's
    (`scip_apply._publish`) names its ID and the digest of the parts its apply read
    (`scip_jobs.parts_digest`), so the row names the attempt that moved, which other parts
    sent under the ID do not match (`scip_apply._moved`, `CodeRepo._unmoved_applies`), and
    for a late batch `past`, the later commit whose build it moved the watermark back from:
    a later batch of a commit that one follows is late too (`scip_delta.watermark_past`).
    It also holds `base`, the commit the batch's build ran from, where that build listed
    every file of its tier its window moved, so none for a delta that skipped a file or for
    a Go batch, one module's (`scip_apply._listed_base`), and for a late batch `past_base`,
    the one the replaced detail held for the build of `past`, each where it is a full commit
    id (`moved_bases_of`): a build from a late batch's commit to the later one covered
    exactly the window between (`scip_delta.later_build_base`). `since`, 0 for none, is the
    version the attempt's rows are read from, by which its files are found where an upload
    replaces its parts once it moved (`moved_since_of`, `entry_lock.mark_reopened_rows`)."""
    held: dict[str, object] = {"batch": batch_id, "digest": digest}
    if since:
        held["since"] = since
    if past:
        held["past"] = past
    for key, value in (("base", base), ("past_base", past_base)):
        if _FULL_ID.fullmatch(value := value.strip().lower()):
            held[key] = value
    return json.dumps(held, separators=(",", ":"))


def moved_detail_of(detail: object) -> tuple[str, str, str]:
    """The batch ID, the parts' digest and the later commit `moved_detail` wrote; "", ""
    and "" for a detail it did not write, as a clear's reason, a native move's that named
    no apply or a build's before this one. A native pass's move that named its apply reads
    as that apply (`PASS_APPLY` and the commit), "" and "" (`pass_moved`)."""
    held = _json_object(detail)
    return str(held.get("batch") or ""), str(held.get("digest") or ""), str(held.get("past") or "")


def moved_bases_of(detail: object) -> tuple[str, str]:
    """The base of the batch's build and, for a late batch, the base of the build of the
    later commit it kept, that `moved_detail` wrote; "" for each it did not write, as a
    native pass's move and an earlier release's batch write none."""
    held = _json_object(detail)
    return str(held.get("base") or ""), str(held.get("past_base") or "")


def moved_since_of(detail: object) -> int:
    """The version the rows of the attempt `moved_detail` names are read from; 0 for a
    detail that holds none, as a native pass's move and an earlier release's batch."""
    return int(_json_object(detail).get("since") or 0)


def moved_attempt_of(entry: Mapping[str, Any] | None) -> MovedAttempt | None:
    """The attempt of an uploaded batch whose move the watermark row `entry` records, or
    recorded until a clear took it (`cleared_detail`); None for a native pass's move, and a
    move that kept no `since`, as an earlier release's batch."""
    detail, commit = (entry or {}).get("detail"), str((entry or {}).get("value") or "")
    if not commit:
        return named_over_of(detail)
    batch_id, digest, _ = moved_detail_of(detail)
    since = moved_since_of(detail)
    if not (batch_id and since) or pass_moved(detail):
        return None
    return MovedAttempt(batch_id, digest, since, commit)


def pass_moved(detail: object) -> bool:
    """Whether a native pass's move wrote `detail` beside its commit: it names the apply
    the pass named under its tier's `applying_key` (`PASS_APPLY`,
    `entry_lock.pass_move_detail`), no batch, so the watermark vouches for every file of
    the tier as one whose move named none does."""
    return moved_detail_of(detail)[0].startswith(PASS_APPLY)


def same_commit(one: str, other: str) -> bool:
    """Whether two ids are spellings of one commit: equal, or either an abbreviation of the
    other, as a build that applied where no mirror held its commit stored it."""
    return bool(one and other) and (one.startswith(other) or other.startswith(one))


def moved_by(entry: Mapping[str, Any] | None, commit: str, batch_id: str, digest: str) -> bool:
    """Whether the watermark row `entry` records the move of the attempt of `batch_id` that
    read the parts of `digest`, at `commit` (`moved_detail`), by either's spelling of it: a
    mirror that fetched the commit between two attempts spells it out for the second."""
    if not entry or not same_commit(str(entry.get("value") or ""), commit):
        return False
    return moved_detail_of(entry.get("detail"))[:2] == (batch_id, digest)


def named_since(version: int) -> int:
    """The version the rows of an apply a tier's `applying_key` names are read from, from
    `version`, which no row of the apply precedes: that version less the servers' clock
    margin (`CLOCK_MARGIN_S`), since the key row's version is on ClickHouse's clock or the
    upload's server's and a row's on its writer's, so a row another build wrote from then
    until the apply reads as the apply's (`entry_lock.named_batch`,
    `CodeRepo.scip_stale_paths`)."""
    return version - CLOCK_MARGIN_S * 1_000_000_000


class TierSpec(NamedTuple):
    producer: str
    tool: str
    label: str
    watermark_key: str
    workers: tuple[str, ...]
    note: str


# Order is the order the cards are shown in when several tiers are live.
TIERS: tuple[TierSpec, ...] = (
    TierSpec(
        "clang",
        "scip-clang",
        "C++",
        "scip_commit",
        ("code_scip_full", "code_scip_delta", "code_scip_apply"),
        "Precise cross-TU call graph. A full index seeds it and runs weekly; deltas per merge.",
    ),
    TierSpec(
        "typescript",
        "scip-typescript",
        "TypeScript / JavaScript",
        "scip_commit_ts",
        ("code_scip_ts_delta",),
        "Per-merge delta in the tier's working tree; JavaScript is read via the tsconfig.",
    ),
    TierSpec(
        "go",
        "scip-go",
        "Go",
        "scip_commit_go",
        ("code_scip_go_delta",),
        "Per-merge delta in the tier's working tree, one build per module.",
    ),
    TierSpec(
        "python",
        "scip-python",
        "Python",
        "scip_commit_py",
        ("code_scip_py_delta", "code_scip_apply"),
        "Per-merge delta in the tier's working tree; a first run indexes the tree.",
    ),
    TierSpec(
        "jvm",
        "scip-java",
        "Java / Kotlin / Scala",
        "scip_commit_jvm",
        ("code_scip_jvm_delta", "code_scip_apply"),
        "Per-merge delta in the tier's working tree, one build per Maven, Gradle or sbt root "
        "the window touches; a first run indexes the tree. Uploads through code.scip_ingest "
        "move it too.",
    ),
)
WATERMARK_KEYS: tuple[str, ...] = tuple(t.watermark_key for t in TIERS)
# Every compiler tier's producer: the loops over the checkouts an entry may have
# (checkout_for each) walk these.
TIER_PRODUCERS: tuple[str, ...] = tuple(t.producer for t in TIERS)

# How far a watermark's stamp sits before the second its reads hold to: `created_at`
# keeps whole seconds, and another host's clock may be up to a second behind this one.
CLOCK_MARGIN = timedelta(seconds=2)

# The tiers whose watermark's time is when the fast tier reached the commit the build
# indexed (the delta's `indexed_at`), on the clock that stamps the fast tier's rows: a
# row written before it holds that commit's bytes, and one indexed at that commit holds
# them whatever its second. Their files read current by age and commit alone
# (`scip_stale_paths`), and no build of theirs ties a row to its commit through a mirror:
# neither its apply (`scip_delta._mark_stale`) nor its move (`scip_apply._publish`)
# marks one. The JVM harness's delta covers every Maven module at once.
INDEXED_AT_TIERS: frozenset[str] = frozenset({"jvm"})

# The source files each tier but the C++ one emits documents for. scip-clang emits one for
# each file its compilation database reaches, whatever its name (`kernel.cu`, `main.mm`,
# a header with no suffix), so the C++ tier owns every path no suffix here names
# (`path_tier`). An entry can run more than one tier (Python and TypeScript in one
# repository); compiler rows carry no producer column, so a full run retires only the
# live paths its own tier owns — never another tier's documents.
SUFFIXES: dict[str, tuple[str, ...]] = {
    "typescript": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
    "go": (".go",),
    "python": (".py", ".pyi"),
    "jvm": (".java", ".kt", ".scala"),
}


# ASCII letters only, as ClickHouse's `lower` folds a path in the store's reads, and the
# harnesses' `[pP][yY]` globs in their windows: `str.lower` folds more (the Kelvin sign to
# `k`), and a file the stale read gave one tier the store's reads would give another.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


# The files beside its sources that each tier's harness reads to decide what its build
# compiles and how it resolves a name: for TypeScript every `.json` file, as a project's
# `references` or `extends` names a config by its path, which the server does not read,
# and `resolveJsonModule` imports one (a config of another ending, which `extends` can
# name too, is not counted), and a lockfile or a workspace file, by name
# (`scip_ts_projects.is_project_config_change`); a Go module's go.mod or go.sum and a
# workspace's go.work, the config scip-python reads at the root (`run_python_delta.sh`),
# and what cmake configures the compilation database from (`run_delta.sh`). A window that
# changes one can change the rows of a file whose bytes it leaves. The JVM tier's batches
# read no window: their watermark is dated by indexed_at.
_TS_CONFIG_NAMES = frozenset(
    {"yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "pnpm-workspace.yaml"}
)
_GO_BUILD_NAMES = ("go.mod", "go.sum", "go.work", "go.work.sum")


def build_input(producer: str, path: str) -> bool:
    """Whether `path` is a file `producer`'s tier reads beside its sources to build them."""
    tier, name = normalize_producer(producer), path.rsplit("/", 1)[-1]
    if tier == "typescript":
        return name.endswith(".json") or name in _TS_CONFIG_NAMES
    if tier == "go":
        return name in _GO_BUILD_NAMES
    if tier == "python":
        return path in ("pyrightconfig.json", "scip-pyrightconfig.json")
    if tier == "clang":
        return name in ("CMakeLists.txt", "compile_commands.json") or name.endswith(".cmake")
    return False


def build_input_specs(producer: str) -> tuple[str, ...]:
    """Git pathspecs that match each build input of a TypeScript or Go tier
    (`build_input`), at the root and below, for a listing of a tree that `build_input`
    then filters; none for another tier."""
    tier = normalize_producer(producer)
    names: tuple[str, ...] = ()
    if tier == "typescript":
        names = tuple(sorted(_TS_CONFIG_NAMES))
    elif tier == "go":
        names = _GO_BUILD_NAMES
    specs = tuple(spec for name in names for spec in (name, f"*/{name}"))
    return ("*.json", *specs) if tier == "typescript" else specs


def path_tier(path: str) -> str:
    """The tier that owns `path`: the one with a suffix it ends in, in either case of an
    ASCII letter, else the C++ tier. That tier's watermark vouches for the file's compiler
    rows (`path_watermark_key`), and its runs alone write or retire them (`owns_path`)."""
    low = path.translate(_ASCII_LOWER)
    return next((tier for tier, suffixes in SUFFIXES.items() if low.endswith(suffixes)), "clang")


def owns_path(producer: str, path: str) -> bool:
    """Whether `path` is the file of `producer`'s tier (`path_tier`), the one tier that
    could have emitted a compiler document for it."""
    return path_tier(path) == normalize_producer(producer)


def owned_suffixes(producer: str) -> tuple[tuple[str, ...], bool]:
    """`owns_path` for a read that picks the tier's paths in SQL, as `(suffixes, owned)`: a
    path is the tier's when its ending in one of `suffixes`, ASCII letters folded as
    `lower` folds them, equals `owned`. A tier's own suffixes and True; for the C++ tier
    every other tier's and False; for a producer of no tier none and True."""
    tier = normalize_producer(producer)
    if tier != "clang":
        return SUFFIXES.get(tier, ()), True
    return tuple(s for suffixes in SUFFIXES.values() for s in suffixes), False


def path_watermark_key(path: str) -> str:
    """The watermark of the tier that owns `path` (`path_tier`): its compiler rows are as
    current as that tier's last run."""
    tier = path_tier(path)
    return next(t.watermark_key for t in TIERS if t.producer == tier)


def normalize_producer(producer: str) -> str:
    """`scip-typescript`, `typescript` and `TypeScript` name the same tier; '' stays ''
    (an entry that defers to its tree)."""
    low = (producer or "").strip().lower()
    if low.startswith("scip-"):
        low = low[len("scip-") :]
    if low in ("cpp", "c++", "c"):
        return "clang"
    return low


def primary_producer(entry_producer: str, state: IndexState) -> str:
    """The tier the entry is configured for; an entry without one (a registry
    row) is the tier whose watermark is set, in TIERS order; '' when none."""
    p = normalize_producer(entry_producer)
    if p:
        return p
    for t in TIERS:
        if _value(state, t.watermark_key):
            return t.producer
    return ""


def compiler_tiers(
    entry_producer: str,
    state: IndexState,
    lags: dict[str, int],
) -> list[dict[str, Any]]:
    """The cards: the primary tier always (its watermark may be unset — a
    repository whose first compiler run has not happened yet), then every
    other tier whose watermark is set. `lags` is keyed by watermark key."""
    primary = primary_producer(entry_producer, state)
    out: list[dict[str, Any]] = []
    for t in TIERS:
        commit = _value(state, t.watermark_key)
        if t.producer != primary and not commit:
            continue
        row = state.get(t.watermark_key) or {}
        out.append(
            {
                "producer": t.producer,
                "tool": t.tool,
                "label": t.label,
                "watermark_key": t.watermark_key,
                "commit": commit,
                "lag": int(lags.get(t.watermark_key, -1)),
                "updated_at": str(row.get("updated_at") or "") if commit else "",
                "primary": t.producer == primary,
                "workers": list(t.workers),
                "note": t.note,
            }
        )
    return out


def state_value(state: IndexState, key: str) -> str:
    """One `code_index_state` row's value as text; "" when unset."""
    return _value(state, key)


def _value(state: IndexState, key: str) -> str:
    v = (state.get(key) or {}).get("value")
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace").rstrip("\x00")
    return str(v or "")


__all__ = [
    "INDEXED_AT_TIERS",
    "SUFFIXES",
    "TIERS",
    "TIER_PRODUCERS",
    "WATERMARK_KEYS",
    "TierSpec",
    "build_input",
    "compiler_tiers",
    "state_value",
    "normalize_producer",
    "owned_suffixes",
    "owns_path",
    "path_tier",
    "path_watermark_key",
    "primary_producer",
]
