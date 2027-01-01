"""A judge's configuration and its fingerprint.

A judged score is a measurement, and the judge is part of the instrument: its models in
tier order, its prompt and rubric text, its request budgets and the code that reads its
reply. `fingerprint` names one configuration in a short string that a run, a label or
a gate records, so that scores judged by two configurations never pool unnoticed.

A `TrustSnapshot` is one fingerprint measured against people's labels: how often the
judge agrees with the people's majority, how many wrong answers it catches, how often it
cannot decide, how stable its repeats are, and what it costs. `passes` reads a snapshot
against the `TrustThresholds` a gate is configured with; a verdict whose judge has no
passing snapshot is advisory.

Pure: no settings, and no I/O but `file_digest`'s read. The bench and the server both
import it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from server.core.hashing import sha256_value
from server.core.judge_fingerprint import FINGERPRINT_RE

_SHA = re.compile(r"[0-9a-f]{64}")
# not a setting: the snapshot file's bound, which snapshot_json and parse_snapshot both
# apply, so what one process writes loads in every other; it grows one pair per cohort.
SNAPSHOT_MAX_CHARS: Final = 16_384
SNAPSHOT_VERSION: Final = 1
# Rates are stored to 4 places, so `youden_j` may differ from tpr - fpr by half the last.
_J_ROUNDING: Final = 0.5e-4
# The tiers of an abstaining judge's cascade, in order, that decide an operative claim.
TIERS: Final = ("checker", "verifier", "second_family", "undecided")


@dataclass(frozen=True, slots=True)
class JudgeConfig:
    """Every input of one judge. `models` holds the first tier, then the models a
    cascade falls back to, in order."""

    models: tuple[str, ...]
    prompt_sha256: str
    rubric_sha256: str
    budgets: tuple[tuple[str, int], ...]
    scoring_sha256: str
    verifier_toolset_sha256: str = ""
    grounding_checker: str = ""


def file_digest(path: Path) -> str:
    """The SHA-256 of the file's bytes, hex: what a model reads verbatim."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text_digest(*parts: str) -> str:
    """The SHA-256, hex, over each part's UTF-8 length (8 bytes, big-endian) then its
    bytes. The length keeps ("ab", "c") apart from ("a", "bc")."""
    h = hashlib.sha256()
    for part in parts:
        data = part.encode()
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


def json_digest(value: Any) -> str:
    """The SHA-256, hex, of the value's canonical JSON (`sha256_value`), so a formatter
    that rewrites a JSON file's layout never changes it."""
    return sha256_value(value)


def fingerprint(config: JudgeConfig) -> str:
    """'jf1:' and the first 32 hex characters of the SHA-256 of the configuration's
    canonical JSON: the models in tier order, the budgets sorted by name, every digest.
    It holds no float, so it is the same on every Python version and platform.

    Raises ValueError on a digest that is not 64 lower-case hex characters (the
    verifier toolset's may be ''), an empty or repeated budget name, a budget that is
    not an int (a bool included), or an empty model name."""
    digests = {
        "prompt": config.prompt_sha256,
        "rubric": config.rubric_sha256,
        "scoring": config.scoring_sha256,
        "verifier_toolset": config.verifier_toolset_sha256,
    }
    for name, digest in digests.items():
        optional = name == "verifier_toolset" and digest == ""
        if not optional and not _SHA.fullmatch(digest):
            raise ValueError(f"judge {name} digest {digest!r} is not 64 lower-case hex characters")
    names = [name for name, _ in config.budgets]
    if not all(names) or len(set(names)) != len(names):
        raise ValueError(f"judge budget names {names!r}: each one non-empty and named once")
    for name, value in config.budgets:
        if type(value) is not int:
            raise ValueError(f"judge budget {name}: {value!r} is not an int")
    if not all(config.models):
        raise ValueError(f"judge models {config.models!r}: a model name is empty")
    doc = {
        "v": 1,
        "models": list(config.models),
        "budgets": sorted([n, v] for n, v in config.budgets),
        **digests,
        "grounding_checker": config.grounding_checker,
    }
    return "jf1:" + sha256_value(doc)[:32]


@dataclass(frozen=True, slots=True)
class TrustSnapshot:
    """One judge fingerprint measured against people's labels. Rates are rounded to 4
    places, and a gate compares its thresholds with the stored figures."""

    fingerprint: str
    labels: int  # answers with a people majority and a usable judgment
    labels_by_cohort: tuple[tuple[str, int], ...]  # sorted by cohort
    agreement: float  # judge == people majority, over the answers the judge decided
    agreement_lower: float  # Wilson 95% lower bound of `agreement`
    wrong_recall: float  # of people-WRONG answers, the share the judge labelled WRONG
    wrong_recall_lower: float  # reported; a gate reads the point figure
    undecided_rate: float  # share of labelled answers the judge left UNDECIDED
    self_agreement: float  # share of answers whose repeat labels are identical
    youden_j: float  # tpr - fpr
    tpr: float  # P(judge CORRECT | people CORRECT), decided answers
    fpr: float  # P(judge CORRECT | people WRONG), decided answers
    n_pos: int
    n_neg: int
    cost_ratio: float  # judge USD / judge budget USD over the labelled answers
    judge_usd_per_item: float
    alpha: float | None  # the recorded risk level of an abstaining judge; None without abstention
    coverage: float  # share of operative claims decided; 1.0 without abstention
    coverage_by_tier: tuple[tuple[str, float], ...]  # TIERS order; () without a cascade
    grounding_agreement: float | None  # grounding checker against the verifier
    grounding_human_agreement: float | None  # people CORRECT among checker-supported answers
    broken: int  # labelled answers the judge could not judge, left out of every rate
    created_at: str  # ISO-8601 UTC with "Z"


@dataclass(frozen=True, slots=True)
class TrustThresholds:
    """The figures a snapshot must reach for its judge's verdicts to stand: gate
    configuration, stated in a run's plan or passed to a gate. Bounds are inclusive."""

    min_labels: int = 100
    min_per_cohort: int = 20
    agreement_lower: float = 0.8
    wrong_recall: float = 0.8
    undecided_max: float = 0.10
    self_agreement: float = 0.9
    min_j: float = 0.6
    cohorts: tuple[str, ...] = ()  # the main cohorts; () reads every cohort present


def tier_coverage(
    counts: Iterable[Mapping[str, int]],
) -> tuple[float, tuple[tuple[str, float], ...]]:
    """(coverage, coverage_by_tier) of an abstaining judge from its operative claims'
    counts by deciding tier: the share some tier decided, and each tier's share in TIERS
    order, rounded to 4 places. (1.0, ()) when no claim was counted."""
    totals: Counter[str] = Counter()
    for c in counts:
        totals.update({t: c.get(t, 0) for t in TIERS})
    n = sum(totals.values())
    if not n:
        return 1.0, ()
    return round(1 - totals["undecided"] / n, 4), tuple((t, round(totals[t] / n, 4)) for t in TIERS)


def passes(s: TrustSnapshot, t: TrustThresholds | None = None) -> tuple[bool, tuple[str, ...]]:
    """(True, ()) when every figure reaches its threshold, else (False, the reason of each
    figure that does not), in a fixed order. `t` defaults to `TrustThresholds()`."""
    t = t or TrustThresholds()
    by_cohort = dict(s.labels_by_cohort)
    reasons = [f"labels {s.labels} < {t.min_labels}"] if s.labels < t.min_labels else []
    reasons += [
        f"cohort {c}: labels {by_cohort.get(c, 0)} < {t.min_per_cohort}"
        for c in t.cohorts or tuple(by_cohort)
        if by_cohort.get(c, 0) < t.min_per_cohort
    ]
    lower = (
        ("agreement lower bound", s.agreement_lower, t.agreement_lower),
        ("wrong-answer recall", s.wrong_recall, t.wrong_recall),
    )
    reasons += [f"{name} {got:g} < {need:g}" for name, got, need in lower if got < need]
    if s.undecided_rate > t.undecided_max:
        reasons.append(f"undecided {100 * s.undecided_rate:.1f}% > {100 * t.undecided_max:g}%")
    floors = (("self-agreement", s.self_agreement, t.self_agreement), ("J", s.youden_j, t.min_j))
    reasons += [f"{name} {got:g} < {need:g}" for name, got, need in floors if got < need]
    return not reasons, tuple(reasons)


# The type each stored figure is read as: a count, a share in [0, 1], Youden's J in
# [-1, 1], a non-negative amount, or one of the structured fields.
_SNAPSHOT_KINDS: Final[dict[str, str]] = {
    "fingerprint": "fingerprint",
    "labels": "count",
    "labels_by_cohort": "cohort_counts",
    "agreement": "share",
    "agreement_lower": "share",
    "wrong_recall": "share",
    "wrong_recall_lower": "share",
    "undecided_rate": "share",
    "self_agreement": "share",
    "youden_j": "j",
    "tpr": "share",
    "fpr": "share",
    "n_pos": "count",
    "n_neg": "count",
    "cost_ratio": "amount",
    "judge_usd_per_item": "amount",
    "alpha": "share?",
    "coverage": "share",
    "coverage_by_tier": "tier_shares",
    "grounding_agreement": "share?",
    "grounding_human_agreement": "share?",
    "broken": "count",
    "created_at": "utc",
}


def parse_snapshot(text: str) -> TrustSnapshot:
    """The snapshot `snapshot_json` wrote. Raises ValueError naming the first problem:
    the size, the version, a missing or unknown key, a figure of the wrong type or range,
    a cohort or tier named twice, tiers out of TIERS order, or two figures that disagree
    (`youden_j` and tpr - fpr, `labels` and the sum of the cohort counts)."""
    if len(text) > SNAPSHOT_MAX_CHARS:
        raise ValueError(
            f"trust snapshot is {len(text):,} characters; at most {SNAPSHOT_MAX_CHARS:,}"
        )
    obj = _json_object(text, "trust snapshot")
    if "version" not in obj:
        raise ValueError("trust snapshot lacks version")
    # JSON's true and 1.0 equal 1 in Python; neither is the integer the writer stores.
    if type(obj["version"]) is not int or obj["version"] != SNAPSHOT_VERSION:
        raise ValueError(
            f"trust snapshot version {obj['version']!r}; this build reads {SNAPSHOT_VERSION}"
        )
    for key in _SNAPSHOT_KINDS:
        if key not in obj:
            raise ValueError(f"trust snapshot lacks {key}")
    if unknown := sorted(obj.keys() - _SNAPSHOT_KINDS.keys() - {"version"}):
        raise ValueError(f"trust snapshot has an unknown key {unknown[0]}")
    s = TrustSnapshot(**{key: _field(obj, key, kind) for key, kind in _SNAPSHOT_KINDS.items()})
    # A gate checks min_j on youden_j and corrects Δ by tpr - fpr, and checks min_labels
    # and min_per_cohort on the two counts: each pair has to tell one figure.
    if abs(s.youden_j - (s.tpr - s.fpr)) > _J_ROUNDING:
        raise ValueError(
            f"trust snapshot youden_j {s.youden_j:g} is not tpr - fpr ({s.tpr - s.fpr:.4f})"
        )
    if (by_cohort := sum(n for _, n in s.labels_by_cohort)) != s.labels:
        raise ValueError(
            f"trust snapshot labels {s.labels} is not the sum of labels_by_cohort ({by_cohort})"
        )
    return s


def snapshot_json(s: TrustSnapshot) -> str:
    """The snapshot as stored: its version and every field, keys sorted, pairs as
    two-item lists, and a closing newline. Raises ValueError past SNAPSHOT_MAX_CHARS,
    measured on the text `parse_snapshot` reads back."""
    text = (
        json.dumps({"version": SNAPSHOT_VERSION, **dataclasses.asdict(s)}, sort_keys=True, indent=1)
        + "\n"
    )
    if len(text) > SNAPSHOT_MAX_CHARS:
        raise ValueError(
            f"trust snapshot is {len(text):,} characters; at most {SNAPSHOT_MAX_CHARS:,}"
        )
    return text


_THRESHOLD_KINDS: Final[dict[str, str]] = {
    "min_labels": "count",
    "min_per_cohort": "count",
    "agreement_lower": "share",
    "wrong_recall": "share",
    "undecided_max": "share",
    "self_agreement": "share",
    "min_j": "j",
    "cohorts": "names",
}


def parse_thresholds(text: str) -> TrustThresholds:
    """A JSON object of `TrustThresholds` fields (`thresholds_from`). Raises ValueError on
    a text that is not a JSON object."""
    return thresholds_from(_json_object(text, "trust thresholds"))


def thresholds_from(obj: Mapping[str, Any]) -> TrustThresholds:
    """`TrustThresholds` from an object of its fields; a field left out keeps its default,
    so `{}` gives the defaults. Raises ValueError on an unknown key or a value of the wrong
    type or range."""
    if unknown := sorted(obj.keys() - _THRESHOLD_KINDS.keys()):
        raise ValueError(f"trust thresholds have an unknown key {unknown[0]}")
    return TrustThresholds(
        **{
            key: _field(obj, key, kind, "trust thresholds")
            for key, kind in _THRESHOLD_KINDS.items()
            if key in obj
        }
    )


def _json_object(text: str, what: str) -> dict[str, Any]:
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        raise ValueError(f"{what} is not a JSON object")
    return obj


def _field(obj: Mapping[str, Any], key: str, kind: str, what: str = "trust snapshot") -> Any:
    """`obj[key]` read as `kind`; a kind ending in "?" may be null."""
    value = obj[key]
    if kind.endswith("?"):
        if value is None:
            return None
        kind = kind[:-1]
    if kind == "fingerprint":
        if not isinstance(value, str) or not FINGERPRINT_RE.fullmatch(value):
            raise ValueError(f"{what} {key} {value}: not jf1 and 32 lower-case hex characters")
        return value
    if kind == "count":
        return _count(value, f"{what} {key}")
    if kind in _RANGES:
        return _number(value, f"{what} {key}", *_RANGES[kind])
    if kind == "utc":
        if not _is_utc(value):
            raise ValueError(f"{what} {key}: {value!r} is not an ISO-8601 UTC time ending in Z")
        return value
    if kind == "names":
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ValueError(f"{what} {key}: {value!r} is not a list of names")
        return tuple(value)
    return _pairs(value, f"{what} {key}", kind)


# kind -> (low, high) of a number
_RANGES: Final[dict[str, tuple[float, float]]] = {
    "share": (0.0, 1.0),
    "j": (-1.0, 1.0),
    "amount": (0.0, math.inf),
}


def _count(value: Any, at: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{at}: {value!r} is not a count")
    return value


def _number(value: Any, at: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{at}: {value!r} is not a number")
    if not low <= value <= high:
        bounds = f"[{low:g}, {high:g}]" if math.isfinite(high) else f"[{low:g}, inf)"
        raise ValueError(f"{at}: {value} is outside {bounds}")
    return float(value)


def _is_utc(value: Any) -> bool:
    """An ISO-8601 date and time ending in Z, with no other offset before it."""
    if not isinstance(value, str) or not value.endswith("Z") or "T" not in value:
        return False
    try:
        return datetime.fromisoformat(value[:-1]).tzinfo is None
    except ValueError:
        return False


def _pairs(value: Any, at: str, kind: str) -> tuple[tuple[str, Any], ...]:
    """A list of [name, figure] pairs: cohort counts by cohort, or tier shares in TIERS
    order."""
    if not isinstance(value, list) or not all(
        isinstance(p, list) and len(p) == 2 and isinstance(p[0], str) and p[0] for p in value
    ):
        raise ValueError(f"{at}: {value!r} is not a list of [name, figure] pairs")
    names = [name for name, _ in value]
    if len(set(names)) < len(names):
        raise ValueError(f"{at}: {Counter(names).most_common(1)[0][0]} is named twice")
    if kind == "cohort_counts":
        return tuple(sorted((name, _count(n, f"{at} {name}")) for name, n in value))
    unknown = [name for name in names if name not in TIERS]
    if unknown:
        raise ValueError(f"{at}: tier {unknown[0]} is not one of {', '.join(TIERS)}")
    if names != sorted(names, key=TIERS.index):
        raise ValueError(f"{at}: tiers {', '.join(names)} are not in the order {', '.join(TIERS)}")
    return tuple((name, _number(share, f"{at} {name}", 0.0, 1.0)) for name, share in value)
