"""Whether the answer loop cites the document an identifier names and never one whose
identifier only contains it, in a namespace with documents.

Run it only on the owner's request: `run` spends model money, one answer a line of the
set (30 for `identifiers`), on the deployment's assistant route.

Protocol. `build` writes the set's synthetic documents into `--namespace` through
`knowledge.upsert`, under `bench/assistant-corpus/`. For each line of
`bench/fixtures/assistant_corpus/identifiers.jsonl`, an identifier such as `OPS-12`, it
writes:

- the target, which names the identifier with its owner and state;
- a case variant (`ops-12` in a note), the same identifier in other letters;
- two decoys whose identifiers only contain it: one with a digit after it (`OPS-120`),
  one with a letter before it (`XOPS-12`), each with another owner and state.

`run --set identifiers` asks each line's question through `POST /v1/assistant.ask` and
judges the answer from its citations: a line passes when a verified citation names its
target and no citation names a decoy. An answer runs in corpus mode only in a namespace
whose catalogue holds a document source or a repository's document set, so `run` reads
`knowledge.catalog` first and stops with `withheld` when it holds neither: the documents
alone do not make a corpus. Name a namespace that registers a source, as an operator's
corpus namespace does. `clean` deletes the documents `build` wrote, by address.

Verdict: `pass` when at least `--min-share` (by default every line) of the answered lines
pass; `fail` otherwise; `withheld` when the catalogue holds no corpus or a question
errored. Exit code 0 on `pass`, 1 on `fail`, 3 on `withheld`. The answers, their cited
refs and each line's result go to `--out`, by default
`bench/results/assistant_corpus_<set>.json`.

Run:

    PYTHONPATH=$PWD .venv/bin/python bench/assistant_corpus.py build \\
        --url "$LOOM_BASE_URL" --token-file <token file> --org <org> --namespace <ns>
    PYTHONPATH=$PWD .venv/bin/python bench/assistant_corpus.py run --set identifiers \\
        --url "$LOOM_BASE_URL" --token-file <token file> --org <org> --namespace <ns>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Literal

import httpx

from bench._http import post_json

FIXTURE: Final = Path(__file__).resolve().parent / "fixtures" / "assistant_corpus"
RESULTS: Final = Path(__file__).resolve().parent / "results"
SETS: Final = ("identifiers",)
# The catalogue cards that make a namespace a document corpus for an answer.
CORPUS_CARDS: Final = frozenset({"source", "repository_set"})

Verdict = Literal["pass", "fail", "withheld"]
_EXIT: Final[dict[Verdict, int]] = {"pass": 0, "fail": 1, "withheld": 3}
Post = Callable[[str, dict[str, Any]], Any]


@dataclass(frozen=True)
class Line:
    id: str
    question: str
    identifier: str
    owner: str
    state: str
    target_uri: str
    variant_uri: str
    decoy_uris: tuple[str, ...]


@dataclass(frozen=True)
class Judged:
    id: str
    passed: bool
    target_cited: bool
    decoys_cited: tuple[str, ...]
    refs: tuple[str, ...]
    error: str = ""


def load(name: str, root: Path = FIXTURE) -> list[Line]:
    """The lines of the set `name`."""
    rows = [json.loads(x) for x in (root / f"{name}.jsonl").read_text().splitlines() if x]
    return [Line(**{**row, "decoy_uris": tuple(row["decoy_uris"])}) for row in rows]


def decoys(identifier: str) -> tuple[str, str]:
    """The identifiers that only contain `identifier`: a digit after it, a letter before."""
    return f"{identifier}0", f"X{identifier}"


def documents(line: Line) -> list[dict[str, Any]]:
    """The documents `build` writes for `line`: target, case variant, then each decoy."""
    others = ("archived", "unassigned")
    docs = [
        {
            "source_uri": line.target_uri,
            "title": line.identifier,
            "content": f"{line.identifier} is owned by the {line.owner} team. "
            f"Its state is {line.state}.",
        },
        {
            "source_uri": line.variant_uri,
            "title": f"Notes on {line.identifier.lower()}",
            "content": f"The weekly review looked at {line.identifier.lower()} again and "
            "left its owner and state as recorded.",
        },
    ]
    for uri, decoy, state in zip(line.decoy_uris, decoys(line.identifier), others, strict=True):
        docs.append(
            {
                "source_uri": uri,
                "title": decoy,
                "content": f"{decoy} is owned by the release team. Its state is {state}.",
            }
        )
    return docs


def judge(line: Line, answer: Mapping[str, Any]) -> Judged:
    """`line`'s result from `answer` (an `assistant.ask` reply): the target cited with a
    verified citation, and no decoy cited at all."""
    citations = [c for c in answer.get("citations") or [] if c.get("kind") == "doc"]
    refs = tuple(str(c.get("ref", "")) for c in citations)
    verified = {str(c.get("ref", "")) for c in citations if c.get("verified")}
    target = line.target_uri in verified
    cited_decoys = tuple(uri for uri in line.decoy_uris if uri in refs)
    return Judged(line.id, target and not cited_decoys, target, cited_decoys, refs)


def verdict(judged: Sequence[Judged], *, min_share: float = 1.0) -> Verdict:
    """`withheld` when a line errored or none ran; `pass` when at least `min_share` of
    the lines passed; `fail` otherwise."""
    if not judged or any(j.error for j in judged):
        return "withheld"
    return "pass" if sum(j.passed for j in judged) >= min_share * len(judged) else "fail"


def holds_corpus(post: Post, org: str, namespace: str) -> bool:
    """Whether `namespace`'s catalogue holds a document source or repository set card."""
    body = {"org": org, "namespace": namespace, "include_items": True, "fields": ["items"]}
    out = post("/v1/knowledge.catalog", body)
    cards = [*(out.get("sources") or []), *(out.get("repository_sets") or [])]
    return any(card.get("type") in CORPUS_CARDS for card in cards)


def build(post: Post, org: str, namespace: str, lines: Sequence[Line]) -> int:
    written = 0
    for line in lines:
        for doc in documents(line):
            post("/v1/knowledge.upsert", {"org": org, "namespace": namespace, **doc})
            written += 1
    return written


def clean(post: Post, org: str, namespace: str, lines: Sequence[Line]) -> int:
    deleted = 0
    for line in lines:
        for doc in documents(line):
            body = {"org": org, "namespace": namespace, "source_uri": doc["source_uri"]}
            post("/v1/knowledge.delete", body)
            deleted += 1
    return deleted


def run(post: Post, org: str, namespace: str, lines: Sequence[Line]) -> list[Judged]:
    judged: list[Judged] = []
    for line in lines:
        body = {"org": org, "namespace": namespace, "question": line.question}
        try:
            answer = post("/v1/assistant.ask", body)
        except httpx.HTTPError as e:
            judged.append(Judged(line.id, False, False, (), (), error=str(e)[:200]))
            continue
        judged.append(judge(line, answer))
        print(f"{line.id}: {'pass' if judged[-1].passed else 'fail'}", file=sys.stderr)
    return judged


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("command", choices=("build", "run", "clean"))
    ap.add_argument("--set", dest="set_name", choices=SETS, default="identifiers")
    ap.add_argument("--url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    ap.add_argument("--token-file", type=Path, help="a file holding a token for the namespace")
    ap.add_argument("--org", required=True)
    ap.add_argument("--namespace", required=True)
    ap.add_argument("--min-share", type=float, default=1.0)
    ap.add_argument("--out", type=Path, help="the result file of `run`")
    args = ap.parse_args(argv)
    token = args.token_file.read_text().strip() if args.token_file else ""
    lines = load(args.set_name)
    with httpx.Client() as client:

        def post(path: str, body: dict[str, Any]) -> Any:
            url = f"{args.url.rstrip('/')}{path}"
            return post_json(client, url, body, token=token, timeout_s=660.0)

        if args.command == "build":
            print(f"wrote {build(post, args.org, args.namespace, lines)} documents")
            return 0
        if args.command == "clean":
            print(f"deleted {clean(post, args.org, args.namespace, lines)} documents")
            return 0
        if not holds_corpus(post, args.org, args.namespace):
            print("verdict: withheld: the namespace's catalogue holds no document source")
            return _EXIT["withheld"]
        judged = run(post, args.org, args.namespace, lines)
    result = verdict(judged, min_share=args.min_share)
    out = args.out or RESULTS / f"assistant_corpus_{args.set_name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    report = {"set": args.set_name, "verdict": result, "lines": [asdict(j) for j in judged]}
    out.write_text(json.dumps(report, indent=2) + "\n")
    passed = sum(j.passed for j in judged)
    print(f"{passed}/{len(judged)} lines pass; verdict: {result}; written to {out}")
    return _EXIT[result]


if __name__ == "__main__":
    raise SystemExit(main())
