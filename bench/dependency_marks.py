"""How often a memory's changed dependency is worth a second look, over real history.

A read of a memory names the functions, methods and constants its linked code calls or reads
that changed since the memory was written. A change there need not touch what the memory says,
so this replay collects the marks a reader would have seen and has a sample of them labelled.
No model is called: the notes are linked by the names in their text, and a person or an agent
that did not write the code labels the sample.

    notes    Writes notes to replay for a repository whose own cannot be published: --size
             paragraphs, drawn with a fixed --seed, of the messages of the last --commits
             first-parent commits of --rev, each a note of its commit's time. Only a
             paragraph counts that names something in a file its commit changed, tests left
             out, and those are the note's files. Give `replay` the same --rev and no more
             --commits than `notes`, or a note may be written before its own commit.
    replay   One repository. Takes the last --commits first-parent commits of --rev, indexes
             the oldest whole, brings the index forward --every commits at a time and at each
             of these steps writes the notes of --export last written since the step before
             (those older than the range at its first commit) and runs the link pass. Keeps
             each mark `memory.get` would have shown after a pass, once per note, definition
             and commit, with the note's text, the linked code and the definition's diff. A
             mark with no diff to show is left out: git no longer pairs the definition's file
             with the one it was renamed from.
    sample   Draws --size marks of the replays named, all repositories together, with a
             fixed --seed, and writes them with `worth_a_look: null`. Fewer marks than that
             are refused.
    score    Counts the labelled file, by language too. `passes` is true when at least half
             of the sample was worth a second look. A mark without a label is refused.

A label is `true` when, reading the note and the diff, the change could make the note wrong or
incomplete, so that a reader does well to look at the code first, and `false` otherwise.

--export is the answer of `namespace.snapshot` for the notes' namespace, or what `notes`
wrote. Only its active notes of no single user are written, each with the `files` its export row
holds. --git-dir is a full clone, which the replay only reads.

The replay writes to the ClickHouse of --env-file, in namespaces named after --run, and leaves
its rows there: give it a migrated ClickHouse of its own, and a new --run for each replay.

    PYTHONPATH=$PWD .venv/bin/python bench/dependency_marks.py notes \\
        --git-dir ../widgets/.git --out notes.json
    PYTHONPATH=$PWD .venv/bin/python bench/dependency_marks.py replay --env-file .env \\
        --git-dir ../widgets/.git --remote https://github.com/acme/widgets.git \\
        --export notes.json --run widgets-1 --out widgets.json
    PYTHONPATH=$PWD .venv/bin/python bench/dependency_marks.py sample widgets.json gears.json \\
        --out labels.json
    PYTHONPATH=$PWD .venv/bin/python bench/dependency_marks.py score labels.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from difflib import unified_diff
from itertools import accumulate
from pathlib import Path
from typing import Any

from bench.code_dependents_replay import _GitNoSubject, full_index, load_env

ORG = "bench"
# the passes a repository's links may take to reach one commit: each reads a bounded part
PASSES = 50

type Json = dict[str, Any]


# ---- notes from a repository's own history -----------------------------------------------

_TRAILER = re.compile(r"[A-Z][\w-]*: \S")


def stated(message: str) -> list[str]:
    """The paragraphs of a commit message, each as one line: not its title, the title of a
    commit squashed into it, a paragraph of `Word: text` lines (its trailers) or an indented
    block."""
    out = []
    for block in re.split(r"\n\s*\n", message.strip())[1:]:
        lines = block.splitlines()
        title = len(lines) == 1 and block.startswith("* ")
        if not (title or block[0].isspace() or all(_TRAILER.match(line) for line in lines)):
            out.append(" ".join(block.split()))
    return out


def _reached(times: Iterable[int]) -> list[int]:
    """When each commit of a history, oldest first, was made, from its commit times: one may
    carry an earlier time than the commit before it."""
    return list(accumulate(times, max))


async def notes(args: argparse.Namespace) -> list[Json]:
    """`args.size` notes in the shape of an export, each with its `files`."""
    from server.code.app.index import gitrepo
    from server.code.domain.anchor import bare_name, mentions
    from server.code.domain.index.test_gate import is_test_path
    from server.memory.domain.files import MAX_FILES

    git_dir, prefixes = str(Path(args.git_dir).resolve()), tuple(args.prefix) or ("",)
    log = await gitrepo.run(
        git_dir,
        "log",
        "--first-parent",
        "--name-only",
        f"--max-count={args.commits}",
        "--format=%x1e%H%x1f%ct%x1f%B%x1f",
        await gitrepo.resolve_commit(git_dir, args.rev),
    )
    commits = [entry.split("\x1f") for entry in log.split("\x1e")[1:]]
    made = _reached(int(time) for _, time, *_ in reversed(commits))
    pool = [
        (sha, at, changed, n, text)
        for (sha, _, message, changed), at in zip(commits, reversed(made), strict=True)
        for n, text in enumerate(stated(message))
    ]
    random.Random(args.seed).shuffle(pool)
    out: list[Json] = []
    for sha, at, changed, n, text in pool:
        names = [bare_name(m.name) for m in mentions(text)]
        # git puts an empty line around a commit's paths
        paths = [
            p for p in changed.split("\n") if p and p.startswith(prefixes) and not is_test_path(p)
        ]
        if not (names and paths):
            continue
        files = await gitrepo.grep_paths(
            git_dir, sha, names, tuple(paths), limit=MAX_FILES, literal_paths=True, word=True
        )
        if not files:
            continue
        out.append(
            {
                "agent": "history",
                "user_id": "-",
                "status": "active",
                "memory_key": f"commit/{sha[:12]}/{n}",
                "value": json.dumps(text),
                "tags": [],
                "files": files,
                "created_at": datetime.fromtimestamp(at, UTC).isoformat(),
                "updated_at": None,
            }
        )
        if len(out) == args.size:
            return out
    raise SystemExit(f"{len(out)} paragraphs name code, fewer than the {args.size} to write")


# ---- the sample and its labels ---------------------------------------------------------


def _place(mark: Mapping[str, Any]) -> tuple[str, ...]:
    names = "repository", "agent", "memory_key", "path", "symbol", "commit"
    return tuple(str(mark[name]) for name in names)


def sample(marks: Iterable[Json], size: int, seed: int) -> Json:
    """`size` of `marks` to label, the same ones whatever order they come in."""
    pool = sorted(marks, key=_place)
    if len(pool) < size:
        raise SystemExit(f"{len(pool)} marks, fewer than the {size} to label")
    drawn = random.Random(seed).sample(pool, size)
    return {
        "seed": seed,
        "size": size,
        "of": len(pool),
        "marks": [m | {"worth_a_look": None} for m in drawn],
    }


def score(labelled: Mapping[str, Any]) -> Json:
    """What the labels say: how many of the sample were worth a second look."""
    marks = labelled["marks"]
    unlabelled = sum(not isinstance(m["worth_a_look"], bool) for m in marks)
    if unlabelled or len(marks) != labelled["size"]:
        raise SystemExit(
            f"{unlabelled} of {len(marks)} marks have no label, in a sample of {labelled['size']}"
        )
    every, worth = Counter[str](), Counter[str]()
    for m in marks:
        every[m["language"]] += 1
        worth[m["language"]] += m["worth_a_look"]
    return {
        "marks": len(marks),
        "worth_a_look": worth.total(),
        "passes": 2 * worth.total() >= len(marks),
        "languages": {
            language: {"marks": n, "worth_a_look": worth[language]}
            for language, n in sorted(every.items())
        },
    }


# ---- the replay ------------------------------------------------------------------------


def by_commit(notes: Iterable[Json], times: Sequence[int]) -> list[list[Json]]:
    """The notes of an export to write at each commit of a history, oldest first, whose
    commit times are `times`: each at the last commit made by the time it was written."""
    reached = _reached(times)
    due: list[list[Json]] = [[] for _ in times]
    for note in notes:
        if note["status"] != "active" or note["user_id"] != "-":
            continue
        said = datetime.fromisoformat(note["updated_at"] or note["created_at"])
        at = (said if said.tzinfo else said.replace(tzinfo=UTC)).timestamp()
        due[max(0, bisect_right(reached, at) - 1)].append(note)
    return due


class Replay:
    def __init__(self, args: argparse.Namespace) -> None:
        from server.code.domain.index.remote import reference_tag

        self.args = args
        self.git_dir = str(Path(args.git_dir).resolve())
        self.code, self.notes = f"code-{args.run}", f"notes-{args.run}"
        self.tag = reference_tag(args.remote)
        if not self.tag:
            raise SystemExit("--remote names no repository: give its URL")
        self.prefixes = tuple(args.prefix) or ("",)
        # of the memories written so far, by id: `memory.set` merges notes of much the same text
        self.heads: dict[str, Json] = {}
        self.marks: dict[tuple[str, ...], Json] = {}
        self.refused = 0

    async def run(self) -> Json:
        from server.code.app.index import gitrepo
        from server.code.app.memory_links import indexed_head

        if await indexed_head(ORG, self.code):
            raise SystemExit(f"--run {self.args.run} has rows of an earlier replay")
        tip = await gitrepo.resolve_commit(self.git_dir, self.args.rev)
        newest = await gitrepo.first_parent_times(self.git_dir, tip, self.args.commits)
        history = newest[::-1]
        notes = json.loads(Path(self.args.export).read_text())["memories"]
        due = by_commit(notes, [time for _, time in history])
        at, waiting = "", list[Json]()
        for i, (commit, _) in enumerate(history):
            waiting += due[i]
            if i % self.args.every and commit != tip:
                continue
            await self._index(at, commit)
            await self._write(waiting)
            await self._follow(commit)
            await self._collect(commit)
            at, waiting = commit, []
            print(f"{i + 1}/{len(history)} {commit[:12]}: {len(self.marks)} marks", flush=True)
        return {
            "repository": self.args.remote,
            "head": tip,
            "commits": len(history),
            "notes": len(self.heads),
            "notes_refused": self.refused,
            "marks": sorted(self.marks.values(), key=_place),
        }

    async def _index(self, before: str, commit: str) -> None:
        """What the ingest worker does for one commit, for the range `before`..`commit` and
        without a context pack; the whole tree for the first."""
        from server.code.app.index import gitrepo
        from server.code.app.index.ingest import ingest_file, tombstone_file
        from server.code.app.index.pass_budget import CodeIngestResult
        from server.code.app.index.pass_commit import _ingest_commit
        from server.code.store.index import CodeRepo, build_row
        from server.embedding.fake import FakeNGramEmbedder
        from server.settings import settings

        repo, embedder = CodeRepo(), FakeNGramEmbedder(dim=settings.embedding_dim)
        if not before:
            counts = await full_index(
                repo,
                gitrepo,
                ingest_file,
                org=ORG,
                ns=self.code,
                git_dir=self.git_dir,
                sha=commit,
                prefixes=self.prefixes,
                model=embedder.model_name,
                concurrency=8,
                label="first commit",
            )
            if counts["errors"]:
                raise SystemExit(f"{counts['errors']} files of {commit} were not indexed")
            return
        result = CodeIngestResult()
        await _ingest_commit(
            repo,
            ORG,
            self.code,
            self.git_dir,
            before,
            commit,
            embedder=embedder,
            llm=None,
            describe=False,
            prefixes=self.prefixes,
            result=result,
            build_pack=None,
            estimate_tokens=None,
            build_row=build_row,
            gitrepo=_GitNoSubject(gitrepo),
            ingest_file=ingest_file,
            tombstone_file=tombstone_file,
        )
        if result.errors:
            raise SystemExit(f"{commit} was not indexed: {result.errors}")
        await repo.set_state(ORG, self.code, "git_head", commit)

    async def _write(self, notes: Sequence[Json]) -> None:
        """Write `notes` and link them to the commit indexed last."""
        from server.core.errors import ValidationError
        from server.memory.api.models_crud import MemorySetInput
        from server.memory.app import code_links
        from server.memory.app.code_link_pass import PassResult
        from server.memory.app.write import handle_memory_set
        from server.memory.store.code_links import memory_heads

        ids = []
        for note in notes:
            tags = [t for t in note["tags"] if not t.startswith("repo:")]
            try:
                out = await handle_memory_set(
                    MemorySetInput(
                        org=ORG,
                        namespace=self.notes,
                        agent=note["agent"],
                        memory_key=note["memory_key"],
                        value=json.loads(note["value"]),
                        tags=[*tags, self.tag],
                        files=note.get("files"),
                    )
                )
            except ValidationError as e:
                self.refused += 1
                print(f"  not written: {note['memory_key']}: {e}")
                continue
            ids.append(str(out.memory_id))
        heads = await memory_heads(ORG, ids)
        result = PassResult()
        await code_links.link_memories(heads, result, refused=())
        if result.errors:
            raise SystemExit(f"the notes were not linked: {result.errors}")
        self.heads |= {
            h["mid"]: h | {"memory_id": h["mid"], "content_sha256": h["sha"]} for h in heads
        }

    async def _follow(self, commit: str) -> None:
        """Run the link pass until every link has its changed callees computed at `commit`."""
        from server.code.app.memory_links import checked_head
        from server.memory.app.code_link_deps import CHECKED
        from server.memory.app.code_link_recheck import recheck_repository

        for _ in range(PASSES):
            result = await recheck_repository(ORG, self.code)
            if result is None:
                return  # no note is linked yet
            if left := result.errors or result.skipped:
                raise SystemExit(f"the links stopped at {commit}: {left}")
            if await checked_head(ORG, self.code, mark=CHECKED) == commit:
                return
        raise SystemExit(f"the links did not reach {commit} in {PASSES} passes")

    async def _collect(self, commit: str) -> None:
        """Keep the marks a reader of each note is shown at `commit` that were not seen
        before. A mark follows its definition through a rename of the file, so each is kept
        under the path and the name inside it that the definition had when it changed."""
        from server.code.app.memory_links import renamed_from
        from server.code.domain.anchor import local_name
        from server.memory.app.code_state import page_states

        states = await page_states(ORG, list(self.heads.values()), within_s=None)
        paths: dict[str, set[str]] = defaultdict(set)
        for shown in states.values():
            for change in shown.deps:
                paths[change.changed_since].add(change.path)
        was = {
            since: await renamed_from(ORG, self.code, since, commit, sorted(some)) or {}
            for since, some in paths.items()
        }
        for memory_id, head in self.heads.items():
            if (state := states.get(memory_id)) is None:
                continue
            for change in state.deps:
                mark = {
                    "repository": self.args.remote,
                    "agent": head["agent"],
                    "memory_key": head["memory_key"],
                    "path": was[change.changed_since].get(change.path, change.path),
                    "symbol": local_name(change.symbol, change.path),
                    "commit": change.changed_since,
                }
                if _place(mark) not in self.marks:
                    callee = change.path, change.symbol
                    row = mark | await self._shown(head, state.links, callee, mark)
                    if row["diff"]:  # none under a path the file did not have at that commit
                        self.marks[_place(mark)] = row

    async def _shown(
        self, head: Json, links: Sequence[Any], callee: tuple[str, str], mark: Json
    ) -> Json:
        """What the one who labels `mark` reads: the note, its linked code that relies on
        what changed (`callee`, where that is now), and the change."""
        from server.code.domain.anchor import language
        from server.memory.app.code_link_pass import text_of

        return {
            "language": language(mark["path"]),
            "note": text_of(head["value"]),
            "linked_code": [
                {"path": a["path"], "symbol": a["qualified_name"]}
                for a in links
                if any((d["path"], d["name"]) == callee for d in a["deps_changed"])
            ],
            "diff": await self._diff(mark["commit"], mark["path"], mark["symbol"]),
        }

    async def _diff(self, commit: str, path: str, name: str) -> str:
        """The definition `name` of `path` before and after `commit`, not the rest of its
        file."""
        from server.code.app.index.gitrepo import resolve_commit
        from server.code.app.memory_links import renamed_from

        parent = await resolve_commit(self.git_dir, f"{commit}^")
        renamed = await renamed_from(ORG, self.code, parent, commit, [path]) or {}
        old = renamed.get(path, path)
        before, after = await self._text(parent, old, name), await self._text(commit, path, name)
        return "\n".join(unified_diff(before, after, old, path, n=1000, lineterm=""))

    async def _text(self, commit: str, path: str, name: str) -> list[str]:
        from server.code.app.memory_links import ParseFailed, parsed
        from server.code.domain.anchor import local_name

        try:
            file = await parsed(ORG, self.code, commit, path)
        except ParseFailed:
            return []
        for d in file.defs if file else ():
            if local_name(d.qualified_name, path) == name:
                return d.shown.splitlines()
        return []


async def replay(args: argparse.Namespace) -> Json:
    from server.core.ch import get_client, sequential_reads, set_query_tag

    client = get_client()
    await client.connect()
    set_query_tag("bench dependency_marks")
    try:
        with sequential_reads():
            return await Replay(args).run()
    finally:
        await client.disconnect()


# ---- the command -----------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = ap.add_subparsers(dest="command", required=True)
    write = commands.add_parser("notes", help="write notes from a repository's commit messages")
    write.add_argument("--git-dir", required=True)
    write.add_argument("--rev", default="HEAD")
    write.add_argument("--prefix", action="append", default=[], help="code only below this path")
    write.add_argument("--commits", type=int, default=1000)
    write.add_argument("--size", type=int, default=200)
    write.add_argument("--seed", type=int, default=0)
    write.add_argument("--out", required=True)
    run = commands.add_parser("replay", help="collect the marks of one repository's history")
    run.add_argument("--env-file", required=True, help="the .env that names the ClickHouse")
    run.add_argument("--git-dir", required=True)
    run.add_argument("--remote", required=True, help="the URL the repository is known by")
    run.add_argument("--rev", default="HEAD")
    run.add_argument("--prefix", action="append", default=[], help="index only below this path")
    run.add_argument(
        "--export",
        required=True,
        help="the notes: a namespace.snapshot answer, or the file notes wrote",
    )
    run.add_argument("--run", required=True, help="names this replay's namespaces")
    run.add_argument("--commits", type=int, default=500)
    run.add_argument("--every", type=int, default=10, help="commits between two steps")
    run.add_argument("--out", required=True)
    draw = commands.add_parser("sample", help="draw the marks to label")
    draw.add_argument("replays", nargs="+", help="the files replay wrote")
    draw.add_argument("--size", type=int, default=50)
    draw.add_argument("--seed", type=int, default=0)
    draw.add_argument("--out", required=True)
    commands.add_parser("score", help="count a labelled sample").add_argument("labels")
    return ap


def _settle_env(args: argparse.Namespace) -> None:
    """What the server settings of a replay are, before they are first read: no model, and
    the repository as the one configured entry."""
    entry = {
        "org": ORG,
        "namespace": f"code-{args.run}",
        "repo": args.remote.removesuffix(".git").split("://")[-1].split("/", 1)[-1],
        "git_dir": str(Path(args.git_dir).resolve()),
        "git_remote": args.remote,
        "path_prefixes": args.prefix,
    }
    os.environ |= {
        "LOOM_CODE_REPOS_JSON": json.dumps([entry]),
        "LOOM_CODE_SELF_SERVICE_ENABLED": "false",
        "LOOM_EMBEDDING_MODEL": "fake-ngram-1024",
        "LOOM_LLM_PROVIDER": "none",
        # what parses must not follow from how busy the machine is
        "LOOM_CODE_PARSE_TIMEOUT_S": "60",
        # a step holds the changes of --every commits, and no worker drains what is over a cap
        "LOOM_CODE_INGEST_MAX_FILES_PER_COMMIT": "100000",
        "LOOM_CODE_INGEST_DEPENDENTS_MAX_FILES": "100000",
    }
    load_env(args.env_file)


def main() -> None:
    args = _parser().parse_args()
    if args.command == "score":
        print(json.dumps(score(json.loads(Path(args.labels).read_text())), indent=1))
        return
    if args.command == "notes":
        written = asyncio.run(notes(args))
        Path(args.out).write_text(json.dumps({"memories": written}, indent=1) + "\n")
        print(f"{len(written)} notes in {args.out}")
        return
    if args.command == "sample":
        found = [json.loads(Path(p).read_text()) for p in args.replays]
        out = sample([m for one in found for m in one["marks"]], args.size, args.seed)
        out["replays"] = [{k: v for k, v in one.items() if k != "marks"} for one in found]
    else:
        _settle_env(args)
        from server.wiring import wire

        wire()
        out = asyncio.run(replay(args))
    Path(args.out).write_text(json.dumps(out, indent=1, default=str) + "\n")
    print(f"{len(out['marks'])} marks in {args.out}")


if __name__ == "__main__":
    main()
