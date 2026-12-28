"""How often a call that shares a registration's key can really reach the function.

`code.callers` lists such calls as candidate sites for the pairs of a language family and a
reason in `server.code.app.registrations.LINKED`. This harness draws the sample that says
which pairs belong there. It needs no server and calls no model: it parses the checkouts as
the ingest does and links their facts with the code that serves them, every pair included.

    sample   Draws --size candidates of one --family over all the checkouts named, with a
             fixed --seed, and prints them with `right: null`. A family with fewer gives all.
    score    Counts a labelled file by pair. `passes`: at least MIN_ROWS rows, at least
             MIN_SHARE of them right.

A label is `true` when, in some run of the program or of its tests, the call at
`call_path:call_line` can call `function` because of the registration at `registered`, and
`false` otherwise. A person or an agent that did not write the code gives it from the
repository's source at the sample's commit, without the `reason`.

    PYTHONPATH=$PWD .venv/bin/python bench/registration_links.py sample --family c \\
        ../git ../haproxy ../postgres
    PYTHONPATH=$PWD .venv/bin/python bench/registration_links.py score \\
        tests/fixtures/registrations/gate.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import subprocess
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

from server.code.app import registrations as served
from server.code.app.index.ingest_parse import parse_with_outcome
from server.code.domain.extract.registrations import MAX_SOURCE_BYTES, registrations
from server.code.domain.index.repos import set_registry_repos
from server.code.store.index.registrations import ROWS_PER_KEY, ROWS_PER_NAME

# what a pair needs to be served: 0.8 is the share asked for, 30 the rows that make it mean
# something
MIN_ROWS = 30
MIN_SHARE = 0.8

type Json = dict[str, Any]


class Checkout:
    """The facts and the functions of a checkout, read as `CodeRepo` gives them."""

    def __init__(self, root: Path, family: str) -> None:
        self.name = root.resolve().name
        self.commit = _git(root, "rev-parse", "HEAD").strip()
        self._facts: list[Json] = []
        # name -> symbol id -> the row: the index has one for the functions of several files
        # that share a qualified name and parameters
        self._functions: dict[str, dict[str, Json]] = defaultdict(dict)
        for path in _git(root, "ls-files").splitlines():
            if served.family(path) == family and not (root / path).is_symlink():
                self._read(root, path)
        self._facts.sort(key=lambda r: (r["key"], r["role"], r["path"], r["line"]))
        self._by: dict[str, dict[str, list[Json]]] = {}
        for field in ("key", "symbol"):
            self._by[field] = defaultdict(list)
            for row in self._facts:
                self._by[field][row[field]].append(row)

    def _read(self, root: Path, path: str) -> None:
        source = (root / path).read_bytes()
        if len(source) > MAX_SOURCE_BYTES:
            return
        parsed, error, _ = parse_with_outcome(path, source)
        if parsed is None or error:
            return
        self._facts += [{**asdict(f), "path": path} for f in registrations(parsed, path)]
        for s in parsed.symbols:
            if s.kind in served.SEED_KINDS:
                self._functions[s.name][s.id] = {
                    "name": s.name,
                    "qualified_name": s.qualified_name,
                    "path": path,
                    "start_line": s.start_line,
                }

    async def registrations_of(
        self, _org: str, _ns: str, symbols: list[str], roles: Collection[str], first: list[str]
    ) -> list[Json]:
        rows = [r for s in symbols for r in self._by["symbol"][s] if r["role"] in roles]
        rows.sort(key=lambda r: (r["path"] not in first, r["path"], r["line"]))
        return rows[:ROWS_PER_NAME]

    async def registrations_at(self, _org: str, _ns: str, keys: list[str]) -> list[Json]:
        read: Counter[tuple[str, str]] = Counter()
        rows = []
        for r in (r for k in keys for r in self._by["key"][k]):
            read[r["key"], r["role"]] += 1
            if read[r["key"], r["role"]] <= ROWS_PER_KEY:
                rows.append(r)
        return rows

    async def symbols_named(
        self, _org: str, _ns: str, names: list[str], *, qualified: list[str], per_name: int
    ) -> list[Json]:
        return [f for name in names for f in list(self._functions[name].values())[:per_name]]

    def registered(self) -> Iterator[Json]:
        """The functions whose name some registration has."""
        named = {r["symbol"].rpartition("::")[2] for r in self._facts}
        return (f for name in sorted(named - {""}) for f in self._functions[name].values())

    async def candidates(self) -> list[Json]:
        pairs = {(f, r) for f in served.FAMILIES.values() for r in served.REASONS}
        rows = []
        for f in self.registered():
            found = await served.seed_registrations(self, "-", "-", [f], linked=pairs)  # type: ignore[arg-type]
            rows += [
                {
                    "repository": self.name,
                    "reason": site["reason"],
                    "function": f["qualified_name"],
                    "defined_at": f"{f['path']}:{f['start_line']}",
                    "registered": [w.text for w in found.facts],
                    "caller": site["caller"],
                    "call_path": site["path"],
                    "call_line": site["line"],
                    "right": None,
                }
                for site in found.sites
            ]
        return rows


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout


def draw(candidates: Iterable[Json], size: int, seed: int) -> Json:
    """`size` of `candidates`, the same ones whatever order they come in."""
    pool = sorted(candidates, key=lambda c: json.dumps(c, sort_keys=True))
    rows = random.Random(seed).sample(pool, min(size, len(pool)))
    return {"seed": seed, "of": len(pool), "rows": rows}


def score(samples: Iterable[Json]) -> dict[str, Json]:
    """The labels of each pair, as `family reason`."""
    out: dict[str, Json] = {}
    for sample in samples:
        labels: dict[str, list[bool]] = defaultdict(list)
        for row in sample["rows"]:
            if not isinstance(row["right"], bool):
                raise SystemExit(f"no label: {row['call_path']}:{row['call_line']}")
            labels[row["reason"]].append(row["right"])
        for reason, right in sorted(labels.items()):
            share = sum(right) / len(right)
            out[f"{sample['family']} {reason}"] = {
                "rows": len(right),
                "right": sum(right),
                "passes": len(right) >= MIN_ROWS and share >= MIN_SHARE,
            }
    return out


async def _sample(args: argparse.Namespace) -> Json:
    """The drawn rows, with the commit of each checkout."""
    set_registry_repos([], frozenset())  # an offline run reads no repository registry
    served.BOUND_S = 60.0
    commits, found = {}, []
    for path in args.checkouts:
        checkout = Checkout(Path(path), args.family)
        commits[checkout.name] = checkout.commit
        found += await checkout.candidates()
    return {"family": args.family, "commits": commits, **draw(found, args.size, args.seed)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sampling = commands.add_parser("sample")
    sampling.add_argument("--family", required=True, choices=sorted({*served.FAMILIES.values()}))
    sampling.add_argument("--size", type=int, default=100)
    sampling.add_argument("--seed", type=int, default=1)
    sampling.add_argument("checkouts", nargs="+")
    scoring = commands.add_parser("score")
    scoring.add_argument("labelled")
    args = parser.parse_args()
    if args.command == "sample":
        out: Any = asyncio.run(_sample(args))
    else:
        out = score(json.loads(Path(args.labelled).read_text())["samples"])
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
