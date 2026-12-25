"""Per-extractor link precision and recall on a labelled link set.

A source profile's reference extractors run over a corpus whose true links are all
labelled, through the path a sync's derive runs them on (`extraction.item_facts`, then
`extraction.contribute`), with no model, no server and nothing seeded. An extractor's
precision is the share of the links it asserts that a label holds; its recall, the share
of the labelled links it is expected to find that it asserts. Both carry Wilson 95%
intervals. The `all` row scores the union of every extractor's links against every
label.

The fixture folder holds:

* `profile.json`: the source profile, in the shape `knowledge.source.profile` takes;
* `corpus.jsonl`: one item a line, `{owner, kind, title, body, author}`, where `owner`
  is the item's address and `kind` the source kind its sync records;
* `gold.jsonl`: one labelled link a line, `{owner, relation, target, expected_by}`,
  where `expected_by` names the ids of the extractors expected to find it. The labels
  are complete: a link an extractor asserts that no line holds is a false positive.

`--write-doc` writes docs/benchmarks/link-quality.md, and `--check-doc` writes nothing
and exits 1 when that page differs from what this checkout renders. The unit suite runs
the check, so every release carries a current report. Run outputs go to `--out`.

    PYTHONPATH=$PWD .venv/bin/python bench/link_quality.py [--fixture DIR] [--out FILE.json]
        [--write-doc | --check-doc]

Exit codes: 0 done; 1 the page is stale; 2 a fixture file refused.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError as ModelError

from server.knowledge.app.source_profile import compiled_extractors
from server.knowledge.domain import extraction, source_fields
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import DeriveInput, ItemRef
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile
from server.tracker.domain.test_signal import wilson_interval

ROOT: Final = Path(__file__).resolve().parents[1]
FIXTURE: Final = ROOT / "bench" / "fixtures" / "link_quality"
DOC: Final = ROOT / "docs" / "benchmarks" / "link-quality.md"
# A row with fewer labels than this prints "(n < 50)" beside its rate.
MIN_LABELS: Final = 50
ALL: Final = "all"  # the row of every extractor's links against every label
# The matches one item may assert, far above any corpus item's references, so the
# per-item cap a sync applies drops none.
MATCH_LIMIT: Final = 10_000
# The source key and scope the corpus items are derived under: the asserters name the key.
SOURCE: Final = "link_quality"
ORG: Final = "bench"
NAMESPACE: Final = "bench-link-quality"
_HEADER: Final = (
    "Extractor",
    "Produced",
    "Correct",
    "Precision [95% CI]",
    "Expected",
    "Found",
    "Recall [95% CI]",
)
_RIGHT: Final = (False, True, True, False, True, True, False)  # the count columns

Triple = tuple[str, str, str]  # (owner, relation, target), both addresses canonical


class FixtureError(ValueError):
    """A fixture file the harness cannot read; the message names the file and line."""


@dataclass(frozen=True, slots=True)
class CorpusItem:
    owner: str  # the item's canonical address
    kind: str  # the source kind its sync records
    title: str
    body: str
    author: str


@dataclass(frozen=True, slots=True)
class GoldLink:
    owner: str  # canonical, as the target
    relation: str
    target: str
    expected_by: frozenset[str]  # the ids of the extractors expected to find it

    @property
    def triple(self) -> Triple:
        return self.owner, self.relation, self.target


@dataclass(frozen=True, slots=True)
class Row:
    extractor: str  # the extractor's label, such as "deployment/closing@1"; ALL for the union
    produced: int
    correct: int
    precision: float | None
    precision_ci95: tuple[float, float] | None
    expected: int
    found: int
    recall: float | None
    recall_ci95: tuple[float, float] | None


# ---------------------------------------------------------------- inputs


def load(fixture: Path) -> tuple[SourceProfile, list[CorpusItem], frozenset[GoldLink]]:
    """The fixture's profile, corpus and labels. FixtureError for a file that is not
    there or not JSON, a row of the wrong shape, an address that is not one, an
    extractor, item or label listed twice, a label whose owner is no corpus item, and a
    label that names an extractor the profile does not run."""
    try:
        profile = SourceProfile.model_validate(_json(fixture / "profile.json"))
    except ModelError as e:
        raise FixtureError(f"profile.json: {e.errors()[0]['msg']}") from e
    ids = [e.id for e in profile.extractors]
    _once(ids, "profile.json: extractor {} is listed twice")
    corpus = [
        CorpusItem(_address(r["owner"], at), r["kind"], r["title"], r["body"], r["author"])
        for at, r in _rows(fixture / "corpus.jsonl", ("owner", "kind", "title", "body", "author"))
    ]
    owners = [it.owner for it in corpus]
    _once(owners, "corpus.jsonl: item {} is listed twice")
    return profile, corpus, _gold(fixture / "gold.jsonl", frozenset(ids), frozenset(owners))


def _gold(path: Path, ids: frozenset[str], owners: frozenset[str]) -> frozenset[GoldLink]:
    gold: dict[Triple, GoldLink] = {}
    for at, row in _rows(path, ("owner", "relation", "target", "expected_by")):
        expected = row["expected_by"]
        if not isinstance(expected, list) or not ids.issuperset(expected):
            raise FixtureError(f"{at}: expected_by is not a list of the profile's extractor ids")
        owner, target = _address(row["owner"], at), _address(row["target"], at)
        link = GoldLink(owner, row["relation"], target, frozenset(expected))
        if owner not in owners:
            raise FixtureError(f"{at}: owner {owner} is no corpus item")
        if link.triple in gold:
            raise FixtureError(f"{at}: the link is labelled twice")
        gold[link.triple] = link
    return frozenset(gold.values())


def _once(values: Sequence[str], refusal: str) -> None:
    if twice := sorted(v for v, n in Counter(values).items() if n > 1):
        raise FixtureError(refusal.format(twice[0]))


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise FixtureError(f"{path.name}: {e.strerror or e}") from e
    except ValueError as e:
        raise FixtureError(f"{path.name}: not JSON") from e


def _rows(path: Path, keys: Sequence[str]) -> list[tuple[str, dict[str, Any]]]:
    """Each row of a JSONL file with where it is, `<file>:<line>`; every key a string
    but `expected_by`."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise FixtureError(f"{path.name}: {e.strerror or e}") from e
    out = []
    for n, line in enumerate(lines, 1):
        where = f"{path.name}:{n}"
        try:
            row = json.loads(line)
        except ValueError as e:
            raise FixtureError(f"{where}: not JSON") from e
        if not isinstance(row, dict) or not all(
            k in row and (k == "expected_by" or isinstance(row[k], str)) for k in keys
        ):
            raise FixtureError(f"{where}: not an object with {', '.join(keys)}")
        out.append((where, row))
    return out


def _address(address: str, where: str) -> str:
    try:
        return canonical(address)
    except ValueError as e:
        raise FixtureError(f"{where}: {address!r} is not an address") from e


# ---------------------------------------------------------------- extraction


def extract(profile: SourceProfile, corpus: Sequence[CorpusItem]) -> dict[str, frozenset[Triple]]:
    """Per extractor label, in profile order, the (owner, relation, target) triples it
    asserts over the corpus. Each container's highest known number is the highest the
    corpus holds, each item's facts come from `extraction.item_facts`, and
    `extraction.contribute` runs every extractor over the item under MATCH_LIMIT.
    FixtureError for a profile that names an extractor this build does not run."""
    loaded = compiled_extractors(profile)
    if loaded.unloaded:
        raise FixtureError(
            f"profile.json: this build does not run {', '.join(loaded.unloaded_ids)}"
        )
    label_of = {ce.asserter(SOURCE): ce.spec.label for ce in loaded.compiled if ce.asserts}
    found: dict[str, set[Triple]] = {label: set() for label in label_of.values()}
    known = extraction.highest_numbers(loaded.container, (it.owner for it in corpus))
    stored = StoredProfile(profile)
    for it in corpus:
        inp = DeriveInput(
            item=ItemRef(ORG, NAMESPACE, it.owner, 1, SOURCE),
            owner_address=it.owner,
            title=it.title,
            text=it.body,
            tags=(),
            metadata={"source_kind": it.kind, source_fields.AUTHOR_KEY: it.author},
            profile=stored,
            writer_is_sync=True,
            known_numbers=known,
            extractors=loaded.compiled,
            container=loaded.container,
        )
        facts = extraction.item_facts(inp, loaded.container)
        c = extraction.contribute(inp, facts, loaded.compiled, profile.trust, limit=MATCH_LIMIT)
        for link in c.links:
            triple = (canonical(link.from_address), link.relation, canonical(link.to_address))
            found[label_of[link.asserter]].add(triple)
    return {label: frozenset(triples) for label, triples in found.items()}


# ---------------------------------------------------------------- scores


def score(produced: Mapping[str, frozenset[Triple]], gold: frozenset[GoldLink]) -> list[Row]:
    """One row per extractor, in `produced` order, then ALL. An extractor's precision is
    its correct triples (in any label) over the triples it asserts; its recall, the
    triples it asserts among the labels that name its rule id in `expected_by`, over
    those labels, so two extractors of one relation are each held only to their own.
    ALL holds the union of every extractor's triples against every label. Wilson 95%
    intervals from `wilson_interval`; a rate and its interval are None over nothing."""
    truth = frozenset(g.triple for g in gold)
    rows = []
    for label, made in produced.items():
        rule = _rule_id(label)
        expected = frozenset(g.triple for g in gold if rule in g.expected_by)
        rows.append(_row(label, made, truth, expected))
    union: frozenset[Triple] = frozenset().union(*produced.values())
    rows.append(_row(ALL, union, truth, truth))
    return rows


def _rule_id(label: str) -> str:
    """The rule id of an extractor label, `<origin>/<id>@<version>`; a rule id holds
    neither `/` nor `@`."""
    return label.partition("/")[2].rpartition("@")[0]


def _row(
    label: str, made: frozenset[Triple], truth: frozenset[Triple], expected: frozenset[Triple]
) -> Row:
    correct, found = len(made & truth), len(made & expected)
    return Row(
        extractor=label,
        produced=len(made),
        correct=correct,
        precision=correct / len(made) if made else None,
        precision_ci95=wilson_interval(correct, len(made)),
        expected=len(expected),
        found=found,
        recall=found / len(expected) if expected else None,
        recall_ci95=wilson_interval(found, len(expected)),
    )


# ---------------------------------------------------------------- the page


def render(rows: Sequence[Row], fixture: Path) -> str:
    """The report page: what is measured, on which fixture, and one table row per
    extractor with ALL last. Deterministic: no date, no commit, no run id."""
    fixture = fixture.resolve()
    shown = fixture.relative_to(ROOT) if fixture.is_relative_to(ROOT) else fixture
    lines = [
        "# Link extraction quality",
        "",
        "Each reference extractor of a source profile runs over a labelled corpus on the path a",
        "sync's derive runs it on, with no model and no server. An extractor's precision is the",
        "share of the links it asserts that a label holds; its recall, the share of the labelled",
        "links it is expected to find that it asserts. Intervals are Wilson 95%, and a rate over",
        f"fewer than {MIN_LABELS} links is marked `(n < {MIN_LABELS})`. The `all` row scores",
        "the union of every extractor's links against every label.",
        "",
        f"The fixture is `{shown.as_posix()}/`: the source profile, a corpus whose text",
        "carries decoys (fenced code, quoted replies, negations, numbers past the container's",
        "highest, links to another container, references to the item itself), and one label",
        "per true link. Generated by `bench/link_quality.py`; the unit suite fails when it is",
        "stale.",
        "",
    ]
    cells = [
        [
            r.extractor if r.extractor == ALL else f"`{r.extractor}`",
            str(r.produced),
            str(r.correct),
            _rate(r.precision, r.precision_ci95, r.produced),
            str(r.expected),
            str(r.found),
            _rate(r.recall, r.recall_ci95, r.expected),
        ]
        for r in rows
    ]
    return "\n".join(lines + _table(cells)) + "\n"


def _table(cells: Sequence[Sequence[str]]) -> list[str]:
    """The table as the repository's Markdown formatter writes it: each column padded to
    its widest cell, counts right-aligned, so formatting the page changes nothing."""
    widths = [max(3, *map(len, col)) for col in zip(_HEADER, *cells, strict=True)]

    def line(row: Sequence[str]) -> str:
        padded = (
            c.rjust(w) if right else c.ljust(w)
            for c, w, right in zip(row, widths, _RIGHT, strict=True)
        )
        return f"| {' | '.join(padded)} |"

    rule = (
        "-" * (w - 1) + ":" if right else "-" * w for w, right in zip(widths, _RIGHT, strict=True)
    )
    return [line(_HEADER), f"| {' | '.join(rule)} |", *map(line, cells)]


def _rate(rate: float | None, ci: tuple[float, float] | None, n: int) -> str:
    if rate is None or ci is None:
        return "n/a"
    small = f" (n < {MIN_LABELS})" if n < MIN_LABELS else ""
    return f"{rate:.3f} [{ci[0]:.3f}, {ci[1]:.3f}]{small}"


# ---------------------------------------------------------------- command


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="link_quality", description="Per-extractor link precision and recall."
    )
    ap.add_argument("--fixture", type=Path, default=FIXTURE, help="the labelled link set")
    ap.add_argument("--out", type=Path, help="write the rows here as JSON")
    page_mode = ap.add_mutually_exclusive_group()
    page_mode.add_argument("--write-doc", action="store_true", help="write the report page")
    page_mode.add_argument(
        "--check-doc", action="store_true", help="exit 1 when the report page is stale"
    )
    args = ap.parse_args(argv)
    try:
        profile, corpus, gold = load(args.fixture)
        rows = score(extract(profile, corpus), gold)
    except FixtureError as e:
        print(f"link_quality: {e}", file=sys.stderr)
        return 2
    page = render(rows, args.fixture)
    if args.out is not None:
        args.out.write_text(json.dumps([asdict(r) for r in rows], indent=2) + "\n")
    if args.check_doc:
        if not DOC.is_file() or DOC.read_text(encoding="utf-8") != page:
            print(
                f"link_quality: {DOC.relative_to(ROOT)} is stale; write it again with "
                "bench/link_quality.py --write-doc",
                file=sys.stderr,
            )
            return 1
        return 0
    if args.write_doc:
        DOC.write_text(page, encoding="utf-8")
    else:
        print("\n".join(page.splitlines()[-len(rows) - 2 :]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
