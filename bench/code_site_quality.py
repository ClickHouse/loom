"""Compare complete call-site captures with reviewed files and with each other."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, Self

from pydantic import BaseModel, model_validator

from bench.code_graph import Name, Stamp
from bench.lesson_grade_attribution import wilson
from server.code.app.index.scip_delta import ScipEdge, ScipSymbol
from server.core.numbers import float32


class Key(Stamp, frozen=True):
    build: Name
    path: Name
    blob: Name


class Call(ScipEdge, strict=True, extra="forbid"):
    from_qualified_name: Name
    to_qualified_name: Name

    @model_validator(mode="after")
    def unambiguous_tier(self) -> Self:
        if self.confidence < 1 and float32(self.confidence) == 1:
            raise ValueError("confidence rounds up to exact")
        return self


class File(BaseModel, strict=True, extra="forbid"):
    path: Name
    deleted: bool = False
    symbols: list[ScipSymbol] = []
    edges: list[Call]
    held_edges: list[Call] = []


class _FileRow(BaseModel, strict=True, extra="forbid"):
    key: Key


class Reference(_FileRow):
    language: Name
    deleted: bool = False
    expected: list[Call]

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.deleted and self.expected:
            raise ValueError("deleted files cannot have calls")
        seen = set()
        for edge in self.expected:
            if edge.edge_kind != "calls" or not edge.site_ranges:
                raise ValueError("labels require located invocations")
            for span in edge.site_ranges:
                site = _identity(edge, span)
                if site in seen:
                    raise ValueError("duplicate invocation label")
                seen.add(site)
        return self


class Capture(_FileRow):
    status: Literal["present", "deleted", "skipped", "unsupported"]
    file: File | None

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.file is None:
            if self.status in {"present", "deleted"}:
                raise ValueError("missing materialized file")
        elif (
            self.status != ("deleted" if self.file.deleted else "present")
            or self.file.path != self.key.path
        ):
            raise ValueError("file and capture disagree")
        elif self.file.deleted and (self.file.edges or self.file.held_edges or self.file.symbols):
            raise ValueError("deleted files must be empty")
        return self


type Site = tuple[str, str, str, str, int, tuple[int, int] | None]
type Evidence = tuple[bool, Site, float]
type Row = dict[str, Any]


def _identity(edge: Call, span: tuple[int, int] | None) -> Site:
    return (
        edge.from_qualified_name,
        edge.from_signature,
        edge.to_qualified_name,
        edge.to_signature,
        edge.line,
        span,
    )


def _ranges(edge: Call) -> list[tuple[int, int]] | tuple[None]:
    return edge.site_ranges or (None,)


def _evidence(edges: list[Call], *, held: bool = False) -> Counter[Evidence]:
    return Counter(
        (held, _identity(edge, span), float32(edge.confidence))
        for edge in edges
        if edge.edge_kind == "calls"
        for span in _ranges(edge)
    )


def _rows(capture: Capture) -> Counter[Evidence]:
    if capture.file is None:
        return Counter()
    return _evidence(capture.file.edges) + _evidence(capture.file.held_edges, held=True)


def _sites(rows: Counter[Evidence], exact: bool) -> Counter[Site]:
    result: Counter[Site] = Counter()
    for (held, site, confidence), count in rows.items():
        if not held and (confidence == 1) == exact:
            result[site] += count
    return result


def _measure(reference: Reference, capture: Capture) -> Counter[str]:
    truth, rows = _evidence(reference.expected), _rows(capture)
    counts: Counter[str] = Counter({capture.status: 1})
    counts["state_errors"] = int(capture.status != ("deleted" if reference.deleted else "present"))
    counts["held"] = sum(n for (held, _, _), n in rows.items() if held)
    for lane in ("exact", "candidate"):
        expected = _sites(truth, lane == "exact")
        actual = _sites(rows, lane == "exact")
        counts[lane + "_expected"] = expected.total()
        counts[lane + "_emitted"] = actual.total()
        counts[lane + "_correct"] = (actual & expected).total()
        counts[lane + "_unlocated"] = sum(n for s, n in actual.items() if s[-1] is None)
        counts[lane + "_negative_violations"] = int(not reference.expected and bool(actual))
    return counts


@dataclass
class Comparison:
    key: Key
    language: str
    clean: Counter[str]
    incremental: Counter[str]
    parity: bool | None


def compare_file(reference: Reference, clean: Capture, incremental: Capture) -> Comparison:
    parity = None
    if clean.file is not None and incremental.file is not None:
        parity = clean.status == incremental.status and _rows(clean) == _rows(incremental)
    return Comparison(
        reference.key,
        reference.language,
        _measure(reference, clean),
        _measure(reference, incremental),
        parity,
    )


def _metrics(counts: Counter[str]) -> Row:
    result: Row = dict(counts)
    for lane in ("exact", "candidate"):
        hits = counts[lane + "_correct"]
        for metric, denominator in (("precision", "emitted"), ("recall", "expected")):
            n = counts[lane + "_" + denominator]
            name = lane + "_" + metric
            result[name] = hits / n if n else None
            result[name + "_wilson95"] = wilson(hits, n) if n else None
    return result


def _summary(group: list[Comparison]) -> Row:
    clean: Counter[str] = Counter()
    incremental: Counter[str] = Counter()
    for pair in group:
        clean.update(pair.clean)
        incremental.update(pair.incremental)
    return {
        "files": len(group),
        "changed": sum(pair.parity is False for pair in group),
        "unknown": sum(pair.parity is None for pair in group),
        "clean": _metrics(clean),
        "incremental": _metrics(incremental),
    }


def _grouped(pairs: list[Comparison], *, languages: bool) -> Row:
    groups: dict[tuple[str, ...], list[Comparison]] = defaultdict(list)
    for pair in pairs:
        key = (pair.language,) if languages else (pair.key.scope, pair.key.repo)
        groups[key].append(pair)
    fields = ("language",) if languages else ("scope", "repo")
    summaries = [
        {**dict(zip(fields, key, strict=True)), **_summary(group)}
        for key, group in sorted(groups.items())
    ]
    macro: Row = {}
    for version in ("clean", "incremental"):
        macro[version] = {}
        for name in ("exact_precision", "exact_recall", "candidate_precision", "candidate_recall"):
            values = [row[version][name] for row in summaries if row[version][name] is not None]
            macro[version][name] = {
                "mean": fmean(values) if values else None,
                "groups": len(values),
            }
    return {"groups": summaries, "macro": macro}


def read_bytes(path: Path, *, sha256: str | None = None) -> bytes:
    raw = path.read_bytes()
    if sha256 is not None and hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError(f"{path} digest mismatch")
    return raw


def load[T: _FileRow](path: Path, model: type[T], *, sha256: str | None = None) -> dict[Key, T]:
    result: dict[Key, T] = {}
    seen = set()
    for number, line in enumerate(read_bytes(path, sha256=sha256).splitlines(), 1):
        item = model.model_validate_json(line, strict=True, extra="forbid")
        key = item.key
        identity = (key.scope, key.repo, key.revision, key.path, key.build)
        if identity in seen:
            raise ValueError(f"{path} line {number} repeats a file")
        seen.add(identity)
        result[key] = item
    if not result:
        raise ValueError(f"{path} has no files")
    return result


def compare(labels: Path, clean: Path, incremental: Path) -> Row:
    references = load(labels, Reference)
    rebuilt, refreshed = load(clean, Capture), load(incremental, Capture)
    if not (references.keys() == rebuilt.keys() == refreshed.keys()):
        raise ValueError("reference and captured file identities must match")
    pairs = [
        compare_file(reference, rebuilt[key], refreshed[key])
        for key, reference in references.items()
    ]
    return report(pairs)


def report(pairs: list[Comparison]) -> Row:
    return {
        "micro": _summary(pairs),
        "languages": _grouped(pairs, languages=True),
        "repositories": _grouped(pairs, languages=False),
        "differences": [
            dict(key=p.key.model_dump(), parity=p.parity)
            for p in pairs
            if not p.parity or p.clean["state_errors"] or p.incremental["state_errors"]
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("labels", "clean", "incremental"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.labels, args.clean, args.incremental), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
