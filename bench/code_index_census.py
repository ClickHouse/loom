"""Estimate full and incremental code-index work from local Git objects without indexing."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from server.code.app.index import gitrepo
from server.code.app.index.denylist import (
    GENERATED_REFUSAL,
    Denylist,
    is_generated,
    load_denylist,
    takes_path,
    under_prefixes,
)
from server.code.app.index.ingest_parse import detect_lang, is_lane
from server.code.app.index.producer_inference import infer_producers
from server.code.domain.extract.lang_reference import REFERENCE_LANG, REFERENCE_MAX_BYTES
from server.code.domain.index.repos import RepoConfig
from server.code.domain.index.test_gate import is_test_path
from server.settings import settings

# Retain only one bounded page of source, even if the server's file cap is disabled.
_PAGE = 16 << 20
_FILES = 256
Row = dict[str, Any]


@dataclass(frozen=True)
class Blob:
    path: str
    oid: str
    size: int
    available: bool = True


@dataclass(frozen=True)
class Plan:
    blob: Blob
    action: str
    category: str
    lang: str = ""
    parse: bool = False


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        env=os.environ | {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
    )


def revision(repo: Path, ref: str) -> str:
    return (
        _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    )


def _tree(repo: Path, sha: str) -> Iterator[Blob]:
    # NUL delimiters preserve tabs, spaces and newlines inside paths.
    records = _git(repo, "ls-tree", "-r", "--full-tree", "-l", "-z", sha)
    for entry in records.split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            _, kind, oid, size = meta.split()
            if kind == b"blob":
                available = size.isdigit()
                yield Blob(
                    os.fsdecode(path), oid.decode(), int(size) if available else 0, available
                )


def _pages(repo: Path, sha: str) -> Iterator[list[Blob]]:
    page: list[Blob] = []
    size = 0
    for blob in _tree(repo, sha):
        if page and (len(page) >= _FILES or size + blob.size > _PAGE):
            yield page
            page, size = [], 0
        page.append(blob)
        size += blob.size
    if page:
        yield page


def _category(path: str, source: bytes) -> str:
    parts = set(path.lower().split("/")[:-1])
    if parts.intersection({"vendor", "third_party", "third-party", "node_modules", "contrib"}):
        return "vendor"
    if is_generated(path, source) or ".generated." in path.lower():
        return "generated"
    if parts.intersection({"fixture", "fixtures", "testdata", "__fixtures__"}):
        return "fixture"
    return "test" if is_test_path(path) else "other"


def classify(blob: Blob, source: bytes, rules: Denylist, cap: int) -> Plan:
    path = blob.path
    reason = rules.refusal(path, source)
    kind = _category(path, source)
    if reason == "excluded: binary":
        return Plan(blob, "binary", "binary")
    if reason and not reason.startswith(GENERATED_REFUSAL):
        return Plan(blob, "excluded", kind)
    if cap and blob.size > cap:
        return Plan(blob, "oversize", kind)
    if len(source) != blob.size:
        return Plan(blob, "unknown", kind)
    lang = detect_lang(path, source)
    if not lang or (lang == REFERENCE_LANG and len(source) > REFERENCE_MAX_BYTES):
        return Plan(blob, "unsupported", kind)
    parse = is_lane(path, lang)
    if kind == "other" and parse:
        kind = "production"
    if reason:
        return Plan(blob, "declare", kind, lang, parse)
    action = (
        "lexical" if lang == REFERENCE_LANG or rules.embed_excluded(path) else "embed_candidate"
    )
    return Plan(blob, action, kind, lang, parse)


async def _page(
    cfg: RepoConfig, sha: str, rules: Denylist, blobs: list[Blob], cap: int
) -> list[Plan]:
    def readable(b: Blob) -> bool:
        # Paths that cannot travel over the UTF-8 wire have no reliable lane.
        return b.available and not any(0xDC80 <= ord(c) <= 0xDCFF for c in b.path)

    eligible = [
        b
        for b in blobs
        if readable(b) and takes_path(cfg.path_prefixes, rules, b.path, declared=True)
    ]
    bound = min(cap or _PAGE, _PAGE)
    sources = await gitrepo.read_blobs(
        cfg.git_dir,
        [b.oid for b in eligible if b.size <= bound],
        max_bytes_each=bound,
        max_total=_PAGE,
    )
    results: list[Plan] = []
    for b in blobs:
        if not under_prefixes(cfg.path_prefixes, b.path):
            results.append(Plan(b, "out_of_scope", "excluded"))
        elif not readable(b):
            results.append(Plan(b, "unknown", "unknown"))
        elif not takes_path(cfg.path_prefixes, rules, b.path, declared=True):
            results.append(Plan(b, "excluded", _category(b.path, b"")))
        elif b.size > bound:
            try:
                await gitrepo.show_local_commit_file(cfg.git_dir, sha, b.path, bound)
            except gitrepo.BlobTooLarge as exc:
                results.append(classify(b, exc.head, rules, cap))
            else:
                results.append(Plan(b, "unknown", "unknown"))
        elif (source := sources.get(b.oid)) is None:
            results.append(Plan(b, "unknown", "unknown"))
        else:
            results.append(classify(b, source, rules, cap))
    return results


async def inspect_tree(repo: Path, cfg: RepoConfig, sha: str) -> dict[str, Plan]:
    rules = await load_denylist(cfg, sha, gitrepo.show_local_commit_file)
    plans = {}
    for page in _pages(repo, sha):
        rows = await _page(cfg, sha, rules, page, settings.code_ingest_max_file_bytes)
        for plan in rows:
            plans[plan.blob.path] = plan
    return plans


def rates(data: list[Row]) -> dict[str, tuple[float, float]]:
    """Range of observed end-to-end processing seconds per input byte in each lane."""
    result: dict[str, tuple[float, float]] = {}
    for r in data:
        size, seconds, lang = r["bytes"], r["seconds"], r["language"]
        if (
            not isinstance(lang, str)
            or not lang
            or type(size) is not int
            or size <= 0
            or type(seconds) not in (int, float)
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            raise ValueError("expected positive byte and time observations per language")
        unit = seconds / size
        low, high = result.get(lang, (unit, unit))
        result[lang] = (min(low, unit), max(high, unit))
    return result


def summary(plans: list[Plan], timing: dict[str, tuple[float, float]], samples: int) -> Row:
    counts: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    lanes: dict[str, Row] = {}
    examples: dict[str, list[str]] = {}
    for p in plans:
        counts[p.action] += 1
        categories[p.category] += 1
        if samples and len(examples.setdefault(p.action, [])) < samples:
            examples[p.action].append(p.blob.path)
        if p.lang:
            lane = lanes.setdefault(p.lang, dict(files=0, bytes=0, symbol_files=0, embed_bytes=0))
            lane["files"] += 1
            lane["bytes"] += p.blob.size
            lane["symbol_files"] += int(p.parse)
            if p.action == "embed_candidate":
                lane["embed_bytes"] += p.blob.size
    for lang, lane in lanes.items():
        lane["seconds_range"] = (
            [r * lane["bytes"] for r in timing[lang]] if lang in timing else None
        )
    return dict(
        files=len(plans),
        bytes=sum(p.blob.size for p in plans),
        unknown_sizes=sum(not p.blob.available for p in plans),
        actions=dict(counts),
        categories=dict(categories),
        languages=lanes,
        samples=examples,
    )


async def census(
    repo: Path,
    cfg: RepoConfig,
    ref: str,
    base: str,
    samples: int,
    timing: dict[str, tuple[float, float]],
) -> Row:
    if not 0 <= samples <= 10:
        raise ValueError("samples must be between zero and ten per action")
    sha = revision(repo, ref)
    head = await inspect_tree(repo, cfg, sha)
    report: Row = dict(
        revision=sha,
        file_cap=settings.code_ingest_max_file_bytes,
        compiler_candidates=infer_producers(
            path
            for path, p in head.items()
            if p.lang and ("/" not in path or path.endswith("/go.mod"))
        ),
        initial=summary(list(head.values()), timing, samples),
    )
    if base:
        parent = revision(repo, base)
        before = await inspect_tree(repo, cfg, parent)
        changed = [p for name, p in head.items() if p != before.get(name)]
        report.update(
            base=parent,
            changed=summary(changed, timing, samples),
            removed=len(before.keys() - head.keys()),
            unchanged=len(head) - len(changed),
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--revision", default="HEAD")
    parser.add_argument("--base", default="")
    parser.add_argument("--prefix", action="append", default=[])
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--embed-exclude", action="append", default=[])
    parser.add_argument("--exclude-generated", action="store_true")
    parser.add_argument("--include-contrib", action="store_true")
    parser.add_argument("--ignore-file", default=".loomignore")
    parser.add_argument("--samples", type=int, default=0)
    parser.add_argument("--observations", type=Path)
    args = parser.parse_args()
    cfg = RepoConfig(
        org="offline",
        namespace="offline",
        repo="local/source",
        git_dir=os.fsdecode(_git(args.repo, "rev-parse", "--absolute-git-dir").rstrip(b"\n")),
        git_remote="",
        git_branch="",
        github_token="",
        path_prefixes=tuple(args.prefix),
        exclude=tuple(args.exclude),
        embed_exclude=tuple(args.embed_exclude),
        exclude_generated=args.exclude_generated,
        include_contrib=args.include_contrib,
        ignore_file=args.ignore_file,
    )
    timing = rates(json.loads(args.observations.read_bytes())) if args.observations else {}
    result = asyncio.run(census(args.repo, cfg, args.revision, args.base, args.samples, timing))
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
