"""Summarize paired support investigations from an operator's CSV. No model calls."""

from __future__ import annotations

import argparse
import csv
import math
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from statistics import median

type Row = dict[str, str]


def _number(row: Row, key: str) -> float:
    value = float(row[key])
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{key} must be finite and non-negative")
    if key not in {"seconds", "verified_seconds", "model_usd"} and not value.is_integer():
        raise ValueError(f"{key} must be an integer")
    if key in {"pass", "lead_seen"} and value > 1:
        raise ValueError(f"{key} must be zero or one")
    return value


def _summary(rows: list[Row]) -> dict[str, object]:
    def total(field: str) -> int:
        return sum(int(_number(r, field)) for r in rows)

    correct = total("pass")
    out: dict[str, object] = {
        "sessions": len(rows),
        "correct": correct,
        "leads": total("lead_seen"),
        "source_calls": total("source_calls"),
        "tokens": total("total"),
        "seconds": round(sum(_number(r, "seconds") for r in rows), 3),
    }
    for field in ("duplicate_optional_checks", "skipped_required_checks"):
        out[field] = total(field) if all(r.get(field) for r in rows) else None
    out["median_verified_seconds"] = (
        median(_number(r, "verified_seconds") for r in rows)
        if all(r.get("verified_seconds") for r in rows)
        else None
    )
    out["usd_per_correct"] = (
        round(sum(_number(r, "model_usd") for r in rows) / correct, 6)
        if correct and all(r.get("model_usd") for r in rows)
        else None
    )
    return out


def report(rows: Iterable[Row]) -> list[dict[str, object]]:
    """Compare the same cases within each client. A repeat needs its own run ID."""
    pairs: dict[tuple[str, str, str], dict[str, Row]] = defaultdict(dict)
    arms: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if None in row:
            raise ValueError("Unexpected extra CSV field")
        r = {key: (value or "").strip() for key, value in row.items()}
        client, case, arm = r["client"], r["case"], r["arm"]
        if not client or not case or not arm or not r["prior_type"] or r["prior_type"] == "all":
            raise ValueError(
                "Each session needs a client, case, arm and prior_type distinct from all"
            )
        pair = pairs[client, case, r.get("repeat", "")]
        if arm in pair:
            raise ValueError("Duplicate session. Give repeated pairs a distinct repeat column.")
        pair[arm] = r
        arms[client].add(arm)
    if not pairs:
        raise ValueError("No sessions")
    groups: dict[tuple[str, str, str], list[Row]] = defaultdict(list)
    for (client, _, _), pair in pairs.items():
        if "base" not in pair or len(pair) < 2 or pair.keys() != arms[client]:
            raise ValueError("Each case needs a base and every comparison arm for its client")
        if len({r["prior_type"] for r in pair.values()}) != 1:
            raise ValueError("Prior type differs within a pair")
        for arm, r in pair.items():
            for group in ("all", r["prior_type"]):
                groups[client, group, arm].append(r)
    return [
        {"client": client, "prior_type": prior, "arm": arm, **_summary(group)}
        for (client, prior, arm), group in sorted(groups.items())
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    args = parser.parse_args()
    try:
        with args.csv.open(newline="", encoding="utf-8-sig") as source:
            records = csv.DictReader(source, strict=True)
            headers = [name.strip() for name in records.fieldnames or []]
            if len(headers) != len(set(headers)):
                raise ValueError("Duplicate CSV column")
            records.fieldnames = headers
            result = report(records)
    except (KeyError, ValueError, TypeError, OSError, csv.Error) as error:
        parser.error(str(error))
    import sys

    writer = csv.DictWriter(sys.stdout, fieldnames=list(result[0]))
    writer.writeheader()
    writer.writerows(result)


if __name__ == "__main__":
    main()
