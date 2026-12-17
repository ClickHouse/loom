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
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.code.domain.index.state import IndexState
from server.core.past_time import CLOCK_MARGIN_S

# The JVM producers: `scip-jvm` (the harness) and scip-java, alone or before a
# version (`scip-java 0.10`, `scip-java@0.10`), never a name that only starts so
# (`scip-javascript`).
_JVM_PRODUCER = re.compile(r"(?:jvm|scip-jvm|scip-java)(?:[ @/]|$)")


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


def named_detail(commit: str, uploaded: datetime | None) -> str:
    """The detail a batch writes beside its ID under its tier's `applying_key`: the commit
    it applies, and when its first part arrived (`created_at`, naive UTC), in nanoseconds,
    which every row of every attempt of it follows, one that named itself again after a
    later batch replaced the key included (`entry_lock.named_batch`)."""
    at = 0 if uploaded is None else int(uploaded.replace(tzinfo=UTC).timestamp()) * 10**9
    return json.dumps({"commit": commit, "uploaded": at}, separators=(",", ":"))


def named_detail_of(detail: object) -> tuple[str, int]:
    """The commit and the upload's nanoseconds `named_detail` wrote; "" and 0 for a
    detail it did not write."""
    try:
        held = json.loads(str(detail or ""))
    except ValueError:
        return "", 0
    if not isinstance(held, dict):
        return "", 0
    return str(held.get("commit") or ""), int(held.get("uploaded") or 0)


def named_since(version: int, detail: object = None) -> int:
    """The version the rows of the apply a tier's `applying_key` names are read from, its
    key row's `version` given: that version less the servers' clock margin
    (`CLOCK_MARGIN_S`), since it is on ClickHouse's clock or the upload's server's and a
    row's on its writer's, so a row another build wrote from then until the apply reads
    as the apply's. With the key row's `detail`, from the upload's time instead when it
    is earlier (`named_detail`): no row of any attempt of the apply precedes it, one that
    named itself again after a later batch replaced the key included, whose earlier rows
    that batch marked (`entry_lock.mark_unmoved_rows`). Without, the rows of the attempt
    the key names (`CodeRepo.scip_stale_paths`)."""
    uploaded = named_detail_of(detail)[1]
    first = min(version, uploaded) if uploaded else version
    return first - CLOCK_MARGIN_S * 1_000_000_000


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

# The source files each producer emits documents for. An entry can run more than one
# tier (Python and TypeScript in one repository); compiler rows carry no producer
# column, so a full run retires only the live paths its own producer could have emitted
# — never another tier's documents.
SUFFIXES: dict[str, tuple[str, ...]] = {
    "clang": (
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".c++",
        ".h",
        ".hh",
        ".hpp",
        ".hxx",
        ".h++",
        ".ipp",
        ".inl",
    ),
    "typescript": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
    "go": (".go",),
    "python": (".py", ".pyi"),
    "jvm": (".java", ".kt", ".scala"),
}


def owns_path(producer: str, path: str) -> bool:
    """Whether `producer` could have emitted a compiler document for `path`."""
    return path.lower().endswith(SUFFIXES.get(normalize_producer(producer), ()))


def path_watermark_key(path: str) -> str:
    """The watermark of the tier that owns `path`: its compiler rows are as current as
    that tier's last run. A file no tier owns keeps the C++ key."""
    return next((t.watermark_key for t in TIERS if owns_path(t.producer, path)), "scip_commit")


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
    "compiler_tiers",
    "state_value",
    "normalize_producer",
    "owns_path",
    "path_watermark_key",
    "primary_producer",
]
