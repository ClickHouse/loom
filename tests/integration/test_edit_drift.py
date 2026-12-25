"""After 0, 1, 5, 10 and 20 uncommitted edits, each place a Loom code tool answers holds what
the answer says is there, or the note the plugin's hook prints beside it says that it may not.

`tests/fixtures/edit_drift/repo` is committed and indexed once, and a server in this process
answers sixteen questions over MCP at each checkpoint. Each answer goes through one session of
the hooks the Claude Code plugin ships (`edit-drift.mjs`), under both values of `working_tree`.
`edits.json` holds the edits, in order, and in `callers` the call sites on disk at each
checkpoint, which an answer about callers must hold too, unless the note names them."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from itertools import batched, pairwise
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from server.code.domain.index import repos
from server.settings import settings
from tests.integration._in_process import listening
from tests.integration._indexed_repo import Repo, index_commit
from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

# Its clients declare no session protection: it needs a deployment without the mirror
# latch, and runs before any mirror is made (`_session_protection`).
pytestmark = pytest.mark.undeclared

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/edit_drift"
DRIVER = ROOT / "integrations/claude-code-plugin/tests/e2e/edit-drift.mjs"
REMOTE = "https://github.com/example/edit-drift.git"
NAMESPACE = "code-edit-drift"
# A file after those it calls into, so one pass over them binds each call.
FILES = (
    "orders/store.py",
    "orders/pricing.py",
    "orders/service.py",
    "web/api.ts",
    "web/format.ts",
    "web/page.ts",
)
CHECKPOINTS = (0, 1, 5, 10, 20)
PROBES = {
    "symbol": ("load_orders", "drop_order", "ship_order", "requestJson", "relativeDay"),
    "outline": ("orders/store.py", "orders/pricing.py", "web/format.ts"),
    "callers": ("load_orders", "round_cents", "find_order", "requestJson", "formatPrice"),
    "impact": ("save_order", "refund_cents", "formatDay"),
}
QUESTIONS = [(op, asked) for op, names in PROBES.items() for asked in names]
Place = tuple[str, int]  # a file and a line of it
_DRIFT = json.loads((FIXTURE / "edits.json").read_text())
EDITS: list[dict[str, Any]] = _DRIFT["edits"]
CALLERS: dict[str, dict[str, list[Place]]] = _DRIFT["callers"]

_FUNCTION = re.compile(r"^(?:export )?(?:async )?(?:def|function) (\w+)")
_CHANGE = re.compile(r"(Added|Removed|Not resolved|Moved): ")
_PLACE = re.compile(r"([\w./-]+\.\w+)(?::(\d+)(?: is now line (\d+))?)?")


class Line(NamedTuple):
    """A place an answer gives: `name` is on `line` of the file. With `line` 0 the answer
    names no line, and `name` is in the function `within`."""

    path: str
    line: int
    name: str
    within: str = ""


def _bare(symbol: str) -> str:
    return re.split(r"\W", symbol)[-1]


def claimed(op: str, asked: str, answer: dict[str, Any]) -> list[Line]:
    """The places in the answer of `op` to the question about the name or file `asked`."""
    if op == "symbol":
        # No usage examples: the coding toolset gives only those in tests, and the fixture has none.
        lead = answer.get("lead", [])
        calls = [
            Line(c["path"], c["line"], asked) for d in lead for c in d["callers"].get("top", [])
        ]
        return [Line(d["path"], d["start_line"], asked) for d in answer["definitions"]] + calls
    if op == "outline":
        return [Line(asked, e["start_line"], _bare(e["name"])) for e in answer["entries"]]
    if op == "callers":
        return [Line(e["path"], e["line"], asked) for e in answer["edges"]]
    # A caller of the name asked about calls it; one further away is only where it is.
    rows = [(r["path"], _bare(r["qualified_name"]), r["hop"]) for r in answer["impacted_symbols"]]
    return [Line(path, 0, asked if hop == 1 else name, name) for path, name, hop in rows]


def _functions(root: Path, path: str) -> list[tuple[str, str]]:
    """Each line of a file on disk, with the function it is in."""
    out, within = [], ""
    file = root / path
    for text in file.read_text().splitlines() if file.exists() else ():
        found = _FUNCTION.match(text)
        within = found[1] if found else within
        out.append((text, within))
    return out


def holds(root: Path, c: Line) -> bool:
    """Whether the file on disk has the name where the answer says it is."""
    lines = _functions(root, c.path)
    if c.line:
        lines = lines[c.line - 1 : c.line]
    return any(
        re.search(rf"\b{c.name}\b", text) and c.within in ("", within) for text, within in lines
    )


def _named(note: str) -> tuple[set[Place], set[Place]]:
    """The places of the answer the note doubts, and the places on disk it gives. A file it
    names without a line, line 0, is in both."""
    doubted: set[Place] = set()
    given: set[Place] = set()
    # "no difference" speaks for every file but those the note names after it.
    first, *parts = _CHANGE.split(note.rpartition("no difference.")[2])
    for change, text in [("", first), *batched(parts, 2)]:
        for path, line, now in _PLACE.findall(text):
            if change != "Added" or not line:
                doubted.add((path, int(line or 0)))
            if change == "Added" or now or not line:
                given.add((path, int(now or line or 0)))
    return doubted, given


def flagged(note: str, c: Line) -> bool:
    """Whether the note says that the answer may be wrong there."""
    doubted, _ = _named(note)
    if not c.line:
        return any(path == c.path for path, _ in doubted)
    return bool({(c.path, 0), (c.path, c.line)} & doubted)


def missing(root: Path, sites: Iterable[Place], answer: list[Line], note: str) -> list[Place]:
    """The call sites on disk that neither the answer nor the note gives."""
    _, given = _named(note)
    held = {(c.path, c.line or c.within) for c in answer}
    return [
        (path, line)
        for path, line in sites
        if not {(path, line), (path, _functions(root, path)[line - 1][1])} & held
        and not {(path, 0), (path, line)} & given
    ]


def _apply(root: Path, edit: dict[str, Any]) -> None:
    """One edit of the checkout. `find` is the text it changes, there once: `insert` puts
    `text` above it, `replace` puts `text` in its place, `delete` removes it and `move` puts
    it above `text`. `rename` gives the name `find` the name `text` in every file."""
    op, find, text = edit["op"], edit.get("find", ""), edit.get("text", "")
    file = root / edit["path"]
    if op == "create":
        assert not file.exists(), edit
        file.write_text(text)
        return
    if op == "rename":
        assert re.search(rf"\b{find}\b", file.read_text()), edit
        for path in (p for p in root.rglob("*.*") if p.suffix in (".py", ".ts")):
            old = path.read_text()
            assert text not in old, edit
            if (new := re.sub(rf"\b{find}\b", text, old)) != old:
                path.write_text(new)
        return
    before = file.read_text()
    assert before.count(find) == 1, edit
    if op == "move":
        rest = before.replace(find, "")
        assert rest.count(text) == 1, edit
        file.write_text(rest.replace(text, find + text))
    else:
        file.write_text(before.replace(find, text + find if op == "insert" else text))


def test_the_classifier_flags_and_counts(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return g()\n\n\ndef reg():\n    return 1\n")
    assert holds(tmp_path, Line("a.py", 2, "g"))
    assert not holds(tmp_path, Line("a.py", 1, "g")), "on another line"
    assert not holds(tmp_path, Line("a.py", 5, "g")), "a part of another name"
    assert not holds(tmp_path, Line("a.py", 9, "g")), "past the end"
    assert not holds(tmp_path, Line("b.py", 1, "g")), "no such file"
    assert holds(tmp_path, Line("a.py", 0, "g", "f"))
    assert not holds(tmp_path, Line("a.py", 0, "g", "reg")), "that function calls it no more"

    older = "Loom: older lines: src/a.py, b.ts (deleted)."
    assert flagged(older, Line("src/a.py", 7, "g")) and flagged(older, Line("b.ts", 0, "g", "f"))
    assert not flagged(older, Line("a.py", 7, "g"))
    checked = (
        "Loom checked this answer against the 3 files you changed. Added: a.py:3 f() calls g. "
        "Removed: the call at a.py:4; the call at b.ts:5. Moved: a.py:7 is now line 9, and 2 more "
        "in c.py: search those locally. Not checked: d.py (too large)."
    )
    for place in (("a.py", 4), ("b.ts", 5), ("a.py", 7), ("c.py", 1), ("d.py", 1)):
        assert flagged(checked, Line(*place, "g")), place
    for place in (("a.py", 3), ("a.py", 9), ("b.ts", 7)):
        assert not flagged(checked, Line(*place, "g")), place
    same = "Loom checked this answer against the 1 file you changed: no difference."
    assert not flagged(same, Line("a.py", 1, "g")) and not flagged("", Line("a.py", 1, "g"))
    named = same.replace("the 1 file you changed", "a.py")
    assert not flagged(named, Line("a.py", 1, "g")), "named as a file with no difference"
    part = same + (
        " Not checked: b.py (the server was busy).\nLoom: the lines for b.py are from the indexed "
        "commit; you have a newer version. Go by your file, not these lines."
    )
    assert flagged(part, Line("b.py", 1, "g")) and not flagged(part, Line("a.py", 1, "g"))

    sites = [("a.py", 2)]
    assert missing(tmp_path, sites, [], "") == sites
    assert missing(tmp_path, sites, [Line("a.py", 5, "g")], "") == sites
    assert missing(tmp_path, sites, [Line("a.py", 2, "g")], "") == []
    assert missing(tmp_path, sites, [Line("a.py", 0, "g", "f")], "") == []
    for note, left in (
        ("Added: a.py:2 f() calls g.", []),
        ("Moved: a.py:1 is now line 2.", []),
        ("Moved: a.py:2 is now line 6.", sites),
        ("Removed: the call at a.py:2.", sites),
        ("Loom: 1 file you changed is not in this list: a.py. Grep it for g.", []),
    ):
        assert missing(tmp_path, sites, [], note) == left, note


def test_every_edit_applies_once(tmp_path: Path) -> None:
    """The edits apply in order, one undoes another, and each place `callers` gives holds the
    call at its checkpoint."""
    fixture = FIXTURE / "repo"
    assert {str(p.relative_to(fixture)) for p in fixture.rglob("*.*")} == set(FILES)
    shutil.copytree(fixture, tmp_path, dirs_exist_ok=True)
    kinds = Counter(edit["op"] for edit in EDITS)
    assert kinds == {"insert": 8, "move": 3, "replace": 3, "delete": 3, "rename": 2, "create": 1}
    assert set(CALLERS) == {f"{op} {name}" for op in ("callers", "impact") for name in PROBES[op]}
    for n in range(CHECKPOINTS[-1] + 1):
        if n:
            assert EDITS[n - 1]["n"] == n
            _apply(tmp_path, EDITS[n - 1])
        if n in CHECKPOINTS:
            for probe, at in CALLERS.items():
                for path, line in at[str(n)]:
                    assert holds(tmp_path, Line(path, line, probe.split()[1])), (n, probe, line)
        if n == 8:  # it undoes edit 3, the file's only one so far
            assert (tmp_path / "web/api.ts").read_text() == (fixture / "web/api.ts").read_text()


@contextlib.asynccontextmanager
async def _hooks(
    root: Path, url: str, token: str, mode: str
) -> AsyncIterator[Callable[[dict[str, Any]], Awaitable[str]]]:
    """A session of the plugin's hooks in the checkout `root`: what they add after a call."""
    env = {
        "PATH": os.environ["PATH"],
        "LOOM_BASE_URL": url,
        "LOOM_API_KEY": token,
        "LOOM_WORKING_TREE": mode,
    }
    pipe = asyncio.subprocess.PIPE
    driver = await asyncio.create_subprocess_exec(
        "node",
        str(DRIVER),
        REMOTE,
        cwd=root,
        env=env,
        stdin=pipe,
        stdout=pipe,
        start_new_session=True,
    )
    assert driver.stdin and driver.stdout
    stdin, stdout = driver.stdin, driver.stdout

    async def printed() -> dict[str, Any]:
        async with asyncio.timeout(60):
            line = await stdout.readline()
        assert line, "the session ended; its fault is on stderr"
        return dict(json.loads(line))

    async def note(call: dict[str, Any]) -> str:
        stdin.write(json.dumps(call).encode() + b"\n")
        await stdin.drain()
        return str((await printed())["note"])

    try:
        # Else the hooks take the checkout for one that no index holds, and never compare it.
        assert (await printed())["namespace"] == NAMESPACE
        yield note
    finally:
        stdin.close()
        try:
            async with asyncio.timeout(60):  # above the 45 s the session may take to settle
                ended = await driver.wait()
        except TimeoutError:
            os.killpg(driver.pid, signal.SIGKILL)  # and the hook it waits for
            await driver.wait()
            raise
    assert ended == 0


def _judged(
    root: Path, n: int, op: str, asked: str, answer: dict[str, Any], note: str
) -> tuple[Counter[str], str]:
    """What the table counts of one answer and its note after `n` edits, and the fault in
    them, "" for none."""
    lines = claimed(op, asked, answer)
    assert lines, (op, asked, answer)
    wrong = [c for c in lines if not holds(root, c)]
    unflagged = [f"{c.path}:{c.line or c.within}" for c in wrong if not flagged(note, c)]
    lost = missing(root, CALLERS.get(f"{op} {asked}", {}).get(str(n), []), lines, note)
    count = {
        "claimed": len(lines),
        "right": len(lines) - len(wrong),
        "flagged": len(wrong) - len(unflagged),
        "wrong and unflagged": len(unflagged),
        "missing": len(lost),
    }
    fault = f"{n} edits, {op} {asked}: wrong {unflagged}, missing {lost}, the note {note!r}"
    return Counter(count), fault if unflagged or lost else ""


def _report(mode: str, counts: dict[int, Counter[str]]) -> None:
    """Print the counts by number of edits as a table, in the CI job's summary too."""
    columns = tuple(counts[0])
    rows = [("edits", *columns), ("---",) * (len(columns) + 1)]
    rows += [(str(n), *(str(count[c]) for c in columns)) for n, count in counts.items()]
    table = "\n".join(f"| {' | '.join(row)} |" for row in rows)
    text = f"Places in code answers after local edits, `working_tree: {mode}`\n\n{table}\n\n"
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            out.write(text)


@pytest.mark.slow
@pytest.mark.parametrize("mode", ["note", "send"])
async def test_no_wrong_line_is_unflagged(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    if not shutil.which("node"):
        pytest.skip("the plugin's hooks need node on PATH")
    org = unique_org("edit-drift")
    checkout = Repo(tmp_path / "checkout")
    root = checkout.root
    checkout._git("remote", "add", "origin", REMOTE)
    sha = checkout.commit({path: (FIXTURE / "repo" / path).read_text() for path in FILES})
    entry = repo_config(
        org=org,
        namespace=NAMESPACE,
        repo="example/edit-drift",
        git_dir=str(root / ".git"),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
    )
    monkeypatch.setattr(repos, "_configured_entries", lambda: [entry])
    monkeypatch.setattr(settings, "code_org", org)  # the one the hooks' code.repos lists
    token = mint_test_token(org=org, namespaces=[NAMESPACE], subject="reader", roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-Code-Scope": f"{org}/{NAMESPACE}"}
    counts: dict[int, Counter[str]] = {}
    faults: list[str] = []

    async with (
        listening(monkeypatch) as url,
        httpx.AsyncClient(base_url=url, headers=headers, timeout=60) as client,
    ):
        await index_commit(org, NAMESPACE, checkout, sha, list(FILES))

        async def ask(tool: str, arguments: dict[str, str]) -> dict[str, Any]:
            call = {"name": tool, "arguments": arguments}
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
            response = await client.post("/mcp?toolset=coding", json=request)
            result = response.json()["result"]
            assert result["isError"] is False, result
            return dict(result["structuredContent"])

        async with _hooks(root, url, token, mode) as note_after:
            for start, n in pairwise((0, *CHECKPOINTS)):
                for edit in EDITS[start:n]:
                    _apply(root, edit)
                counts[n] = Counter()
                for op, asked in QUESTIONS:
                    tool = f"loom_code_{op}"
                    arguments = {"path" if op == "outline" else "name": asked}
                    answer = await ask(tool, arguments)
                    note = await note_after({"tool": tool, "input": arguments, "answer": answer})
                    assert n or note == "", (op, asked)  # with no edit there is nothing to say
                    count, fault = _judged(root, n, op, asked, answer, note)
                    counts[n].update(count)
                    if fault:
                        faults.append(fault)

    _report(mode, counts)
    assert not faults, "\n".join(faults)
    # Else no edit moved a place an answer gives, and the notes were not put to the test.
    assert all(counts[n]["flagged"] for n in CHECKPOINTS[1:]), counts
