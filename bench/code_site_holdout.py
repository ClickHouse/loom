"""Check pinned call-site controls and capture provenance before interpreting scores."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PositiveInt

from bench.code_site_quality import (
    Capture,
    Comparison,
    Key,
    Reference,
    Row,
    compare_file,
    load,
    read_bytes,
    report,
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Text = Annotated[str, Field(pattern=r"^\S(?:.*\S)?$")]


class Minimum(BaseModel, strict=True, extra="forbid"):
    positive_files: PositiveInt
    negative_files: PositiveInt
    repositories: int = Field(ge=2)


class Selection(BaseModel, strict=True, extra="forbid"):
    key: Key
    language: Text
    source: Literal["synthetic", "repository", "production_shaped"]
    oracle: Literal["review", "compiler"]
    evidence_sha256: Digest
    inputs_sha256: Digest
    base_revision: Text


class Plan(BaseModel, strict=True, extra="forbid"):
    producer: Text
    version: Text
    labels_sha256: Digest
    languages: dict[Text, Minimum] = Field(min_length=2)
    files: list[Selection] = Field(min_length=1)


class Observation(Capture):
    mode: Literal["clean", "incremental"]
    producer: Text
    version: Text
    inputs_sha256: Digest
    receipt_sha256: Digest
    base_revision: Text | None


def _provenance(plan: Plan, pin: Selection, clean: Observation, incremental: Observation) -> None:
    if (
        clean.mode != "clean"
        or clean.base_revision is not None
        or incremental.mode != "incremental"
        or incremental.base_revision != pin.base_revision
        or incremental.base_revision == pin.key.revision
        or any(
            row.producer != plan.producer
            or row.version != plan.version
            or row.inputs_sha256 != pin.inputs_sha256
            for row in (clean, incremental)
        )
    ):
        raise ValueError(f"capture provenance disagrees with selection for {pin.key}")


def _coverage(pairs: list[Comparison], minimum: Minimum, selected: dict[Key, Selection]) -> Row:
    # A second view, revision or build of one file adds no independent support.
    positives, negatives = set(), set()
    repo_positives, repo_negatives = set(), set()
    gaps: set[str] = set()
    for pair in pairs:
        if pair.parity is not True:
            gaps.add("parity")
        if pair.clean["state_errors"] or pair.incremental["state_errors"]:
            gaps.add("state")
            continue
        if pair.clean["deleted"]:
            continue
        path = pair.key.repo, pair.key.path
        real = selected[pair.key].source == "repository"
        if pair.clean["exact_expected"]:
            positives.add(path)
            if real:
                repo_positives.add(pair.key.repo)
        elif not pair.clean["candidate_expected"]:
            negatives.add(path)
            if real:
                repo_negatives.add(path)
        for counts in (pair.clean, pair.incremental):
            if counts["exact_correct"] != counts["exact_expected"]:
                gaps.add("missing_direct")
            if counts["exact_correct"] != counts["exact_emitted"]:
                gaps.add("false_direct")
            if counts["candidate_negative_violations"]:
                gaps.add("negative_candidate")
    # A path that changes polarity across builds cannot be its own negative twin.
    negatives -= positives
    both = repo_positives & {repo for repo, _ in repo_negatives - positives}
    counts_by_kind = dict(
        positive_files=len(positives), negative_files=len(negatives), repositories=len(both)
    )
    for key, limit in minimum.model_dump().items():
        if counts_by_kind[key] < limit:
            gaps.add(key)
    return {
        **counts_by_kind,
        "required": minimum.model_dump(),
        "verified": not gaps,
        "gaps": sorted(gaps),
    }


def verify(
    manifest: Path,
    labels: Path,
    clean: Path,
    incremental: Path,
    *,
    plan_sha256: str,
    clean_sha256: str,
    incremental_sha256: str,
) -> Row:
    if not all((plan_sha256, clean_sha256, incremental_sha256)):
        raise ValueError("missing independent digest")
    plan = Plan.model_validate_json(read_bytes(manifest, sha256=plan_sha256))
    if len({name.casefold() for name in plan.languages}) != len(plan.languages):
        raise ValueError("language names must be distinct")
    selected = {pin.key: pin for pin in plan.files}
    truth = load(labels, Reference, sha256=plan.labels_sha256)
    rebuilt = load(clean, Observation, sha256=clean_sha256)
    refreshed = load(incremental, Observation, sha256=incremental_sha256)
    if len(selected) != len(plan.files) or not (
        selected.keys() == truth.keys() == rebuilt.keys() == refreshed.keys()
    ):
        raise ValueError("selection, labels and captures must cover exactly the same files")
    evidence = {pin.evidence_sha256 for pin in plan.files}
    before = {row.receipt_sha256 for row in rebuilt.values()}
    after = {row.receipt_sha256 for row in refreshed.values()}
    if before & after or evidence & (before | after):
        raise ValueError("provenance records for labels, clean and incremental must be distinct")
    grouped: dict[str, list[Comparison]] = defaultdict(list)
    for key, pin in selected.items():
        path = PurePosixPath(key.path)
        if (
            any(not value or value != value.strip() for value in key.model_dump().values())
            or path.is_absolute()
            or not path.parts
            or ".." in path.parts
            or str(path) != key.path
            or pin.language not in plan.languages
            or truth[key].language != pin.language
        ):
            raise ValueError(f"invalid selection or language mismatch for {key}")
        _provenance(plan, pin, rebuilt[key], refreshed[key])
        grouped[pin.language].append(compare_file(truth[key], rebuilt[key], refreshed[key]))
    coverage = {
        lang: _coverage(grouped[lang], floor, selected) for lang, floor in plan.languages.items()
    }
    return {
        "check": "pinned_direct_call_controls",
        "verified": all(row["verified"] for row in coverage.values()),
        "coverage": coverage,
        "scores": report([p for group in grouped.values() for p in group]),
        "plan_sha256": plan_sha256,
        "labels_sha256": plan.labels_sha256,
        "clean_sha256": clean_sha256,
        "incremental_sha256": incremental_sha256,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "labels", "clean", "incremental"):
        parser.add_argument(name, type=Path)
    for name in ("plan", "clean", "incremental"):
        parser.add_argument(f"--{name}-sha256", required=True)
    result = verify(**vars(parser.parse_args()))
    print(json.dumps(result, indent=2, sort_keys=True))
    if not result["verified"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
