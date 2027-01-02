"""The callees of linked code that changed since a memory was written
(`server.memory.app.code_link_deps`), in a real git history, over an index and a link store
kept in memory: which links a pass marks and with which commit, what takes a mark away, how
a pass that may read no more resumes, and that a head already computed costs one read."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from itertools import groupby
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import memory_links
from server.code.app.anchor_reads import MirrorLimits, RepoReads
from server.code.domain.anchor import Definition
from server.code.domain.index.test_gate import is_test_path
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.memory.app import code_link_deps
from server.memory.app.code_link_pass import PassResult
from server.memory.domain import code_change
from server.memory.store import code_links as store
from server.settings import settings
from tests.unit.git_repo import git
from tests.unit.test_anchor_follow_subject import CNS, _Repo, _State

RULES = "pkg/rules.py"
BOUNDS = "pkg/bounds.py"
USE = "pkg/use.py"
ONE = 'def limit(n):\n    """Far."""\n    return n > 1\n'
TWO = ONE.replace("1", "2")
THREE = ONE.replace("1", "3")
CALLER = "from pkg.rules import limit\n\n\ndef apply(n):\n    return limit(n)\n"
# `parse` calls `check`: two C files with these static functions share their ids, as do two
# Go files of one package that build for two platforms by their names
C_PARSE = (
    "static int check(char *s) { return 1; }\nstatic int parse(char *s) { return check(s); }\n"
)
GO_PARSE = (
    "package sys\n\nfunc check(s string) int { return 1 }\n\n"
    "func parse(s string) int { return check(s) }\n"
)


async def _defined(commit: str, path: str, name: str) -> Definition:
    """The first overload of `name` in `path`."""
    file = await memory_links.parsed("o", CNS, commit, path)
    assert file is not None
    return next(d for d in file.defs if d.name == name)


def _parses(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The (commit, path) of each file parsed from now on."""
    read: list[tuple[str, str]] = []
    parsed = memory_links.parsed

    async def counted(org: str, cns: str, commit: str, path: str, **kw: Any) -> Any:
        read.append((commit, path))
        return await parsed(org, cns, commit, path, **kw)

    monkeypatch.setattr(memory_links, "parsed", counted)
    return read


class _Index(_State):
    """The definitions, edges and state of `loom.code_*` that a pass reads. An edge names
    the id its callee had when its caller was indexed, and an id two files share holds the
    file indexed last, as a merged row does. The sites of an id are read in `first_paths`
    first, then in path order, as the statement orders them."""

    def __init__(self) -> None:
        super().__init__()
        self.defs: dict[str, Definition] = {}  # symbol id -> definition
        self.edges: list[dict[str, Any]] = []
        self.reads: list[str] = []
        self.asked: list[list[str]] = []  # the ids of each read of edges

    def holds(self, d: Definition) -> str:
        self.defs[d.symbol_id] = d
        return d.symbol_id

    def calls(self, caller: Definition, callee: Definition) -> None:
        self.edges.append(
            {
                "from_symbol_id": self.holds(caller),
                "to_symbol_id": self.holds(callee),
                "path": caller.path,
                "from_qualified_name": caller.qualified_name,
                "to_qualified_name": callee.qualified_name,
            }
        )

    async def get_state(self, org: str, namespace: str, key: str) -> str:
        self.reads.append("state")
        return await super().get_state(org, namespace, key)

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], *, direction: str, per_match: int, limit: int,
        production_only: bool, first_paths: Sequence[str] = (), **_: Any,
    ) -> list[dict[str, Any]]:  # fmt: skip
        self.reads.append("edges")
        self.asked.append(list(ids))
        of = "to_symbol_id" if direction == "callers" else "from_symbol_id"
        rows = sorted(
            (
                e
                for e in self.edges
                if e[of] in ids and not (production_only and is_test_path(e["path"]))
            ),
            key=lambda e: (e[of], e["path"] not in first_paths, e["path"]),
        )
        return [e for _, some in groupby(rows, lambda e: e[of]) for e in list(some)[:per_match]][
            :limit
        ]

    async def ids_at_paths(
        self, org: str, ns: str, places: Sequence[tuple[str, str]], *, members: bool = False
    ) -> dict[tuple[str, str], list[str]]:
        self.reads.append("ids")
        out: dict[tuple[str, str], list[str]] = {}
        for symbol_id, d in self.defs.items():
            at = d.path, d.qualified_name
            if at in places or members and (d.path, at[1].rpartition("::")[0]) in places:
                out.setdefault(at, []).append(symbol_id)
        return out

    async def use_counts(
        self, org: str, ns: str, ids: Sequence[str], *, excluded_paths: str
    ) -> dict[str, int]:
        self.reads.append("counts")
        uses = {
            (e["to_symbol_id"], e["from_symbol_id"])
            for e in self.edges
            if e["to_symbol_id"] in ids and not re.search(excluded_paths, e["path"])
        }
        return Counter(to for to, _ in uses)

    async def parser_definitions(
        self, org: str, ns: str, *, names: Any = None, qualified_names: Any = None
    ) -> list[dict[str, Any]]:
        self.reads.append("definitions")
        return [
            {"path": d.path, "qualified_name": d.qualified_name, "symbol_id": i, "kind": d.kind}
            for i, d in self.defs.items()
            if d.qualified_name in qualified_names
        ]


def _writer(mid: str) -> dict[str, str]:
    """The writer of memory `mid`'s row, which its links name."""
    return {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": f"k-{mid}"}


class _World:
    """A repository, its index and the links of its memories, followed a pass at a time."""

    def __init__(self, repo: _Repo, index: _Index) -> None:
        self.repo, self.index = repo, index
        self.links: list[store.LinkRow] = []
        self.heads: dict[str, dict[str, Any]] = {}
        # other rows of those ids, read after them: a person's kept version in the shadow
        self.kept: list[dict[str, Any]] = []
        self.heads_read: list[str] = []
        self.versions = 256

    async def link(
        self, commit: str, path: str, name: str, *, computed: bool = True, mid: str = "m"
    ) -> None:
        """A memory written at `commit` about `name` of `path`."""
        d = await _defined(commit, path, name)
        # the row and its links are at one place: its name, writer and id
        self.heads.setdefault(mid, {"mid": mid, "sha": "s", "namespace": "agent-a"} | _writer(mid))
        self.links.append(
            store.link_row(
                org="o",
                code_namespace=CNS,
                namespace="agent-a",
                memory_id=mid,
                **_writer(mid),
                path=path,
                qualified_name=d.qualified_name,
                anchored_commit=commit,
                deps_checked_commit=commit if computed else "",
            )
        )

    async def calls(self, commit: str, caller: tuple[str, str], callee: tuple[str, str]) -> None:
        self.index.calls(await _defined(commit, *caller), await _defined(commit, *callee))

    async def follow(self, head: str, *, errors: int = 0) -> PassResult:
        limits = MirrorLimits(5_000, 200, "5000 changed files", "200 files")
        files = RepoReads("o", CNS, limits=limits, label="test links")
        files.versions_left = self.versions
        result = PassResult()
        self.index.reads.clear()
        self.index.asked.clear()
        await code_link_deps.follow_dependencies("o", CNS, head, files, result)
        assert len(result.errors) == errors, result.errors
        return result

    @property
    def mark(self) -> str:
        """The head every link is computed at."""
        found = [v for k, v in self.index.values.items() if k[2].endswith(code_link_deps.CHECKED)]
        return found[0] if found else ""

    def marks(self, i: int = 0) -> list[tuple[str, str]]:
        """The (name, commit) of link `i`'s marks as a read shows them."""
        a = self.links[i]
        times = code_change.clear_times(self.heads[a["memory_id"]])
        (seen,) = code_change.standing([a], *times)
        return [(m["name"].rpartition("::")[2], m["commit"]) for m in seen["deps_changed"]]

    # ---- the link store ----

    async def for_paths(
        self, org: str, cns: Sequence[str], paths: Sequence[str]
    ) -> list[store.LinkRow]:
        return [a for a in self.links if a["path"] in paths]

    async def in_code_namespace(self, org: str, cns: str) -> list[store.LinkRow]:
        return list(self.links)

    async def memory_heads(self, org: str, ids: Sequence[str]) -> list[dict[str, Any]]:
        self.heads_read += ids
        return [self.heads[i] for i in ids if i in self.heads] + [
            h for h in self.kept if h["mid"] in ids
        ]

    async def deps_unchecked(
        self, org: str, cns: str, *, after: str, limit: int
    ) -> list[store.LinkRow]:
        some = sorted(
            (a for a in self.links if not a["deps_checked_commit"] and a["path"] > after),
            key=lambda a: a["path"],
        )
        last = some[limit - 1]["path"] if len(some) > limit else ""
        return [a for i, a in enumerate(some) if i < limit or a["path"] == last]

    async def write_deps(
        self, links: Sequence[tuple[store.LinkRow, list[store.ChangedCallee], int]], commit: str
    ) -> None:
        for a, callees, more in links:
            self.links[self.links.index(a)] = a | {
                "deps_changed": callees,
                "deps_more": more,
                "deps_checked_commit": commit,
            }


@pytest.fixture
def world(tmp_path, monkeypatch) -> _World:
    index = _Index()
    monkeypatch.setattr(memory_links, "CodeRepo", lambda *_: index)
    made = _World(_Repo(tmp_path, monkeypatch), index)

    async def ingest_scope(org: str, cns: str, commit: str) -> Any:
        return SimpleNamespace(takes=lambda path: not path.startswith("vendor/"))

    monkeypatch.setattr(memory_links, "ingest_scope", ingest_scope)
    stored = ("for_paths", "in_code_namespace", "memory_heads", "deps_unchecked", "write_deps")
    for name in stored:
        monkeypatch.setattr(store, name, getattr(made, name))
    return made


async def _caller_of_limit(world: _World, **kw: Any) -> str:
    """The commit a memory about `apply`, which calls `limit`, was written at, computed."""
    base = world.repo.commit({RULES: ONE, USE: CALLER})
    await world.calls(base, (USE, "apply"), (RULES, "limit"))
    await world.follow(base)
    await world.link(base, USE, "apply", **kw)
    return base


async def test_a_changed_callee_marks_its_callers_link_with_the_commit_that_changed_it(world):
    base = await _caller_of_limit(world)
    await world.link(base, RULES, "limit")  # the changed function's own link names no callee
    beside = world.repo.commit({USE: f"{CALLER}\n\ndef other(n):\n    return n\n"})
    await world.follow(beside)
    await world.link(beside, USE, "other", mid="calls nothing")
    changed = world.repo.commit({RULES: TWO})
    head = world.repo.commit({RULES: f"# how far\n{TWO}"})
    result = await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("limit", changed)], [])
    assert (result.deps_marked, world.links[0]["deps_checked_commit"]) == (1, head)
    assert world.heads_read == ["m"]  # the memory of a link that calls none is not read
    assert world.links[0]["deps_changed"][0]["path"] == RULES


async def test_a_head_whose_links_are_computed_costs_the_read_of_the_mark(world):
    base = await _caller_of_limit(world)
    await world.follow(base)
    assert world.index.reads == ["state"]


@pytest.mark.parametrize(
    "text",
    [
        ONE.replace("Far.", "How far a price may go."),
        ONE.replace("n > 1", "n  >  1  # far"),
        "def other(n):\n    return 0\n",
    ],
    ids=["docstring", "comment", "deleted"],
)
async def test_an_edit_that_changes_no_code_and_a_deleted_callee_mark_nothing(world, text):
    await _caller_of_limit(world)
    result = await world.follow(world.repo.commit({RULES: text}))
    assert (world.marks(), result.deps_marked) == ([], 0)


async def test_one_overload_of_two_changes_the_function(world):
    both = "int f(int a) { return a; }\nint f(double a) { return 1; }\n"
    base = world.repo.commit({"src/f.cpp": both, "src/g.cpp": "int g() { return f(1); }\n"})
    await world.calls(base, ("src/g.cpp", "g"), ("src/f.cpp", "f"))
    await world.follow(base)
    await world.link(base, "src/g.cpp", "g")
    head = world.repo.commit({"src/f.cpp": both.replace("return 1", "return 2")})
    await world.follow(head)
    assert world.marks() == [("f", head)]


async def test_a_mark_keeps_its_commit_until_a_revert_takes_it_away(world):
    await _caller_of_limit(world)
    first = world.repo.commit({RULES: TWO})
    await world.follow(first)
    made = world.links[0]["deps_changed"]
    await world.follow(world.repo.commit({RULES: THREE}))
    assert world.links[0]["deps_changed"] == made
    result = await world.follow(world.repo.commit({RULES: ONE}))
    assert (world.marks(), result.deps_cleared) == ([], 1)


async def test_a_change_after_a_confirmation_is_a_new_mark(world):
    await _caller_of_limit(world)
    await world.follow(world.repo.commit({RULES: TWO}))
    world.heads["m"]["confirmed_at"] = naive_utc_now()
    assert world.marks() == []
    head = world.repo.commit({RULES: THREE})
    world.links[0]["deps_changed"][0]["at"] -= timedelta(seconds=1)
    await world.follow(head)
    assert [m["commit"] for m in world.links[0]["deps_changed"]] == [head]


async def test_an_answered_mark_stays_stored_and_shows_again_once_the_answer_is_revoked(world):
    base = world.repo.commit({RULES: ONE, "pkg/other.py": ONE, USE: CALLER})
    await world.calls(base, (USE, "apply"), (RULES, "limit"))
    await world.calls(base, (USE, "apply"), ("pkg/other.py", "limit"))
    await world.follow(base)
    await world.link(base, USE, "apply")
    first = world.repo.commit({RULES: TWO})
    await world.follow(first)
    world.links[0]["deps_changed"][0]["at"] -= timedelta(seconds=2)
    world.heads["m"]["confirmed_at"] = naive_utc_now() - timedelta(seconds=1)
    second = world.repo.commit({"pkg/other.py": TWO})
    await world.follow(second)
    assert world.marks() == [("limit", second)]
    world.heads["m"]["confirmed_at"] = None
    assert world.marks() == [("limit", second), ("limit", first)]


async def test_a_callee_is_followed_through_a_rename_of_its_file(world):
    await _caller_of_limit(world)
    first = world.repo.commit({RULES: TWO})
    await world.follow(first)
    moved = await _moved(world, THREE)
    await world.follow(moved)
    (mark,) = world.links[0]["deps_changed"]
    assert (mark["path"], mark["commit"]) == (BOUNDS, first)


async def _moved(world: _World, text: str) -> str:
    """The commit that renames the file of `limit`, with `text` in it from then on."""
    moved = world.repo.commit({RULES: None, BOUNDS: text, USE: CALLER.replace("rules", "bounds")})
    await world.calls(moved, (USE, "apply"), (BOUNDS, "limit"))
    return moved


@pytest.mark.parametrize(("text", "kept"), [(ONE, False), (THREE, True)], ids=["revert", "edit"])
async def test_a_mark_goes_with_a_callee_whose_file_is_only_renamed(world, text, kept):
    await _caller_of_limit(world)
    first = world.repo.commit({RULES: TWO})
    await world.follow(first)
    (made,) = world.links[0]["deps_changed"]
    result = await world.follow(await _moved(world, TWO))
    here = {**made, "path": BOUNDS, "name": made["name"].replace("rules", "bounds")}
    assert (world.links[0]["deps_changed"], result.deps_marked) == ([here], 0)
    await world.follow(world.repo.commit({BOUNDS: text}))
    assert world.links[0]["deps_changed"] == ([here] if kept else [])


async def test_a_callee_only_renamed_is_no_change(world):
    await _caller_of_limit(world)
    result = await world.follow(await _moved(world, ONE))
    assert (world.marks(), result.deps_marked, result.since_walks) == ([], 0, 0)


@pytest.mark.parametrize("computed", [True, False])
@pytest.mark.parametrize("theirs", ["int n", "char *s"], ids=["other signature", "one signature"])
async def test_a_static_function_is_not_its_namesake_in_another_file(world, computed, theirs):
    a, b = "src/a.c", "src/b.c"
    mine = "static int parse(char *s) { return 1; }\nint run() { return parse(0); }\n"
    other = f"static int parse({theirs}) {{ return 1; }}\n"
    base = world.repo.commit({a: mine, b: other})
    await world.calls(base, (a, "run"), (a, "parse"))
    world.index.holds(await _defined(base, b, "parse"))
    await world.follow(base)
    await world.link(base, a, "run", computed=computed)
    await world.follow(world.repo.commit({b: other.replace("return 1", "return 2")}))
    assert world.marks() == []
    head = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.link(base, a, "run", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("parse", head)], [("parse", head)])


@pytest.mark.parametrize("computed", [True, False])
async def test_a_static_function_whose_row_names_its_namesake_has_its_callees_followed(
    world, computed
):
    """Fails when a link computed whole reads the ids of its own definition from the index
    alone: `parse` of `a.c` and of `b.c` share an id, whose row names `b.c`, so the pair
    `(a.c, parse)` has none there and the change of `check` is never marked. A computed
    link, which the range finds from the changed callee, is a control."""
    a, b = "src/a.c", "src/b.c"
    mine = "static int check(char *s) { return 1; }\n"
    mine += "static int parse(char *s) { return check(s); }\n"
    base = world.repo.commit({a: mine, b: "static int parse(char *s) { return 0; }\n"})
    await world.calls(base, (a, "parse"), (a, "check"))
    world.index.holds(await _defined(base, b, "parse"))
    await world.follow(base)
    await world.link(base, a, "parse", computed=computed)
    head = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([("check", head)], head)


@pytest.mark.parametrize("computed", [True, False])
async def test_a_class_whose_rows_name_its_namesake_has_the_callees_of_its_methods_followed(
    world, computed
):
    """Fails when a link computed whole on a class takes from its file the ids of the class's
    own name alone: `Visitor` and `Visitor::visit` of `a.cpp`, in an anonymous namespace,
    share their ids with those of `b.cpp`, whose rows name `b.cpp`, so the change of `weigh`
    that `visit` calls is never marked. A computed link, which the range finds from the
    changed callee, is a control."""
    a, b = "src/a.cpp", "src/b.cpp"
    mine = "struct Node { int n; };\n\nnamespace {\nint weigh(Node &n) { return 1; }\n\n"
    mine += "class Visitor {\n  void visit(Node &n) { weigh(n); }\n};\n}\n"
    theirs = "struct Node { int n; };\n\nnamespace {\n"
    theirs += "class Visitor {\n  void visit(Node &n) { n.n = 0; }\n};\n}\n"
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, "visit"), (a, "weigh"))
    for name in ("Visitor", "visit"):
        world.index.holds(await _defined(base, b, name))
    await world.follow(base)
    await world.link(base, a, "Visitor", computed=computed)
    head = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([("weigh", head)], head)


@pytest.mark.parametrize("row", ["src/z.c", "src/a.c"], ids=["linked file", "other file"])
async def test_the_calls_of_a_shared_id_are_read_from_the_linked_file_first(
    world, monkeypatch, row
):
    """Fails when the callee read cuts the sites of an id two files share in path order
    alone: with room for one site an id, `parse` of `a.c` fills it, and the change of `check`
    that `parse` of `z.c` calls is never marked on the link to `z.c`. The index has the id
    at the link's place when its row names `z.c` (the read of `_called`); the link's own
    file gives it when the row names `a.c` (the read of `_callees_with_own_file`)."""
    monkeypatch.setattr(memory_links, "SITES_PER_SYMBOL", 1)
    a, z = "src/a.c", "src/z.c"
    mine = "static int check(char *s) { return 1; }\n"
    mine += "static int parse(char *s) { return check(s); }\n"
    theirs = mine.replace("check", "other")
    base = world.repo.commit({a: theirs, z: mine})
    for path in sorted((a, z), key=lambda p: p == row):  # the row names the file held last
        await world.calls(base, (path, "parse"), (path, "check" if path == z else "other"))
    await world.follow(base)
    await world.link(base, z, "parse", computed=False)
    head = world.repo.commit({z: mine.replace("return 1", "return 2")})
    await world.follow(head)
    assert world.marks() == [("check", head)]


async def test_the_links_of_a_file_that_lack_the_same_ids_share_one_read_of_their_calls(
    world, monkeypatch
):
    """Fails when a C++ link reads again the calls of an id it takes from its own file that
    a link of that file read before it, when that read takes again the ids the index gave,
    or when a symbol with more call sites than are read is counted for each read of it. Of
    `Visitor` in `a.cpp`, `leave` has a row of its own, and `visit` and `enter` share theirs
    with `b.cpp`, which name `b.cpp`."""
    monkeypatch.setattr(memory_links, "SITES_PER_SYMBOL", 1)
    a, b = "src/a.cpp", "src/b.cpp"
    mine = "struct Node { int n; };\n\nnamespace {\nint weigh(Node &n) { return 1; }\n\n"
    mine += "class Visitor {\n  void visit(Node &n) { weigh(n); }\n  void enter() {}\n"
    mine += "  void leave(int k) {}\n};\n}\n"
    theirs = "struct Node { int n; };\n\nnamespace {\nclass Visitor {\n"
    theirs += "  void visit(Node &n) { n.n = 0; }\n  void enter() {}\n};\n}\n"
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, "visit"), (a, "weigh"))
    leave = world.index.holds(await _defined(base, a, "leave"))
    visit, enter = [world.index.holds(await _defined(base, b, n)) for n in ("visit", "enter")]
    changed = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.follow(changed)
    for mid in ("first", "second"):
        await world.link(base, a, "Visitor", computed=False, mid=mid)
    await world.link(base, a, "visit", computed=False, mid="method")
    result = await world.follow(world.repo.commit({"vendor/x.cpp": "int x;\n"}))
    assert world.index.asked == [[leave], sorted([enter, visit])]
    assert result.deps_cut == 1
    assert [world.marks(i) for i in range(3)] == [[("weigh", changed)]] * 3


@pytest.mark.parametrize("first", ["class", "methods"])
async def test_a_class_and_its_methods_read_the_calls_of_each_id_of_their_file_once(world, first):
    """Fails when only the links of a file that lack the same set of ids share the read of
    their calls: `Visitor` of `a.cpp` and each of its three methods, whose rows all name
    `b.cpp`, are linked, and the calls of every method are read again for the class or for
    the method, one read of up to four statements each. With the class first, its read
    serves the three methods; with the methods first, each reads its own id and the class
    reads none."""
    a, b = "src/a.cpp", "src/b.cpp"
    methods = ["visit", "enter", "leave"]
    body = "  void enter() {}\n  void leave(int k) {}\n};\n}\n"
    mine = "struct Node { int n; };\n\nnamespace {\nint weigh(Node &n) { return 1; }\n\n"
    mine += f"class Visitor {{\n  void visit(Node &n) {{ weigh(n); }}\n{body}"
    theirs = "struct Node { int n; };\n\nnamespace {\n"
    theirs += f"class Visitor {{\n  void visit(Node &n) {{ n.n = 0; }}\n{body}"
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, "visit"), (a, "weigh"))
    ids = [world.index.holds(await _defined(base, b, name)) for name in methods]
    changed = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.follow(changed)
    linked = ["Visitor", *methods] if first == "class" else [*methods, "Visitor"]
    for name in linked:
        await world.link(base, a, name, computed=False, mid=name)
    await world.follow(world.repo.commit({"vendor/x.cpp": "int x;\n"}))
    reads = [sorted(ids)] if first == "class" else [[i] for i in ids]
    assert world.index.asked == reads
    # a read of calls is an edges, a definitions and an ids statement, and a use count when
    # it finds a callee; the batch, with no id at the links' places, reads no edges
    statements = Counter(world.index.reads)
    assert (statements["edges"], statements["definitions"]) == (len(reads), 1 + len(reads))
    marked = [[("weigh", changed)] if name in ("Visitor", "visit") else [] for name in linked]
    assert [world.marks(i) for i in range(4)] == marked


@pytest.mark.parametrize(
    ("other", "changed", "mine"),
    [
        ("src/a.c", "src/z.c", C_PARSE),
        ("pkg/sys/parse_darwin.go", "pkg/sys/parse_linux.go", GO_PARSE),
    ],
    ids=["c", "go"],
)
async def test_the_callers_of_a_changed_function_in_its_own_file_are_read_first(
    world, monkeypatch, other, changed, mine
):
    """Fails when the read of the callers of what a range changed cuts the sites of an id
    two files share in path order alone: with room for one site an id, `parse` of the file
    that sorts first fills it with its call of its own `check`, and the change of `check` in
    the other never marks the link to that file's `parse`. Two C files with static functions
    share the ids, as do two Go files built for two platforms by their names."""
    monkeypatch.setattr(memory_links, "SITES_PER_SYMBOL", 1)
    base = world.repo.commit({other: mine, changed: mine})
    for path in (other, changed):
        await world.calls(base, (path, "parse"), (path, "check"))
    await world.follow(base)
    await world.link(base, changed, "parse")
    head = world.repo.commit({changed: mine.replace("return 1", "return 2")})
    await world.follow(head)
    assert world.marks() == [("check", head)]


@pytest.mark.parametrize("computed", [True, False])
@pytest.mark.parametrize("shape", ["build", "init"])
async def test_a_go_function_whose_row_names_its_namesake_has_its_callees_followed(
    world, computed, shape
):
    """Fails when a Go link computed whole reads the ids of its own definition from the
    index alone: `open` of `open_linux.go` and of `open_windows.go`, which have no
    `//go:build` line, share an id, as do two `init` functions on the same line of two
    files, and the row names the other file, so the change of what the linked one calls is
    never marked. A computed link, which the range finds from the changed callee, is a
    control."""
    if shape == "build":
        a, b, name, callee = "pkg/sys/open_linux.go", "pkg/sys/open_windows.go", "open", "check"
        mine = GO_PARSE.replace("parse", "open")
        theirs = "package sys\n\nfunc open(s string) int { return 0 }\n"
    else:
        a, b, name, callee = "pkg/sys/a.go", "pkg/sys/b.go", "init", "register"
        mine = "package sys\n\nfunc init() { register() }\n\nfunc register() int { return 1 }\n"
        theirs = "package sys\n\nfunc init() { setup() }\n\nfunc setup() {}\n"
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, name), (a, callee))
    shared = world.index.holds(await _defined(base, b, name))
    assert shared == (await _defined(base, a, name)).symbol_id
    await world.follow(base)
    await world.link(base, a, name, computed=computed)
    head = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([(callee, head)], head)


@pytest.mark.parametrize("computed", [True, False])
async def test_a_go_function_calls_the_namesake_in_its_own_file(world, computed):
    """Fails when the callee a Go caller calls is taken from the index alone: `check` of
    `open_linux.go` and of `open_windows.go` share an id, whose row names
    `open_windows.go`, so its change marks the link to `open` of `open_linux.go`, which
    builds with its own `check` only."""
    a, b = "pkg/sys/open_linux.go", "pkg/sys/open_windows.go"
    mine = GO_PARSE.replace("parse", "open")
    theirs = mine.replace("return 1", "return 3")
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, "open"), (a, "check"))
    world.index.holds(await _defined(base, b, "check"))
    await world.follow(base)
    await world.link(base, a, "open", computed=computed)
    await world.follow(world.repo.commit({b: theirs.replace("return 3", "return 4")}))
    assert world.marks() == []
    head = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.link(base, a, "open", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("check", head)], [("check", head)])


@pytest.mark.parametrize("run", ["pkg/app/run.go", "pkg/run.go"], ids=["sibling", "parent"])
async def test_a_range_reads_no_go_callers_file_for_a_callee_in_another_package(
    world, monkeypatch, run
):
    """Fails when the range reads a Go caller's file to tell which definition it calls
    although the callee's directory has another package scope (`go_dir_scope`): the names of
    each file hold its scope, so no id of the two files is the same, and the read spends a
    version of the pass for nothing. In `pkg/`, the callee's name inside its module is
    `Open`, as in its own file."""
    sys = "pkg/sys/open.go"
    caller = f'package {run.split("/")[-2]}\n\nimport "example.com/m/pkg/sys"\n\n'
    caller += "func Run(s string) int { return sys.Open(s) }\n"
    callee = "package sys\n\nfunc Open(s string) int { return 1 }\n"
    base = world.repo.commit({run: caller, sys: callee})
    await world.calls(base, (run, "Run"), (sys, "Open"))
    await world.follow(base)
    await world.link(base, run, "Run")
    read = _parses(monkeypatch)
    head = world.repo.commit({sys: callee.replace("return 1", "return 2")})
    await world.follow(head)
    assert world.marks() == [("Open", head)]
    assert sorted(read) == sorted([(base, sys), (head, sys)])


@pytest.mark.parametrize("computed", [True, False])
async def test_a_go_function_calls_its_own_namesake_of_an_id_another_language_shares(
    world, computed
):
    """Fails when the package scope check takes a callee of another language for a Go file
    of another package: `check` of package `service` in `web/app/` and of
    `web/app.service.ts` have one qualified name and signature, so one id, whose row names
    the TypeScript file, whose directory has another scope; its change then marks the link
    to `run`, which calls the `check` of its own file."""
    a, b = "web/app/run.go", "web/app.service.ts"
    mine = "package service\n\nfunc check() { println(1) }\n\nfunc run() { check() }\n"
    theirs = "export function check() { return 3; }\n"
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, "run"), (a, "check"))
    shared = world.index.holds(await _defined(base, b, "check"))
    assert shared == (await _defined(base, a, "check")).symbol_id
    await world.follow(base)
    await world.link(base, a, "run", computed=computed)
    await world.follow(world.repo.commit({b: theirs.replace("return 3", "return 4")}))
    assert world.marks() == []
    head = world.repo.commit({a: mine.replace("println(1)", "println(2)")})
    await world.link(base, a, "run", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("check", head)], [("check", head)])


# `run` calls the `check` of its own file
_RUN = "export function check() { return 1; }\n\nexport function run() { return check(); }\n"


@pytest.mark.parametrize("computed", [True, False])
@pytest.mark.parametrize(
    ("a", "b", "theirs"),
    [
        (
            "web/app.service.ts",
            "web/app/check.go",
            "package service\n\nfunc check() { println(3) }\n",
        ),
        ("web/app.service.ts", "web/app/service.ts", "export function check() { return 3; }\n"),
        (
            "lib/index.mjs",
            "lib/index.cjs",
            "function check() { return 3; }\nexports.check = check;\n",
        ),
    ],
    ids=["go", "typescript", "javascript"],
)
async def test_a_function_calls_its_own_namesake_of_an_id_a_file_of_its_module_name_shares(
    world, computed, a, b, theirs
):
    """Fails when a caller outside C, C++ and Go is not read for the definition it calls:
    `check` of `web/app.service.ts` has the qualified name and signature of `check` of
    package `service` in `web/app/` and of `web/app/service.ts`, as `check` of
    `lib/index.mjs` has those of `lib/index.cjs`, so the two share an id, whose row names
    the other file. The other file's change then marks the link to `run`, and a link to it
    computed whole compares the other `check` and misses the change of its own."""
    base = world.repo.commit({a: _RUN, b: theirs})
    await world.calls(base, (a, "run"), (a, "check"))
    shared = world.index.holds(await _defined(base, b, "check"))
    assert shared == (await _defined(base, a, "check")).symbol_id
    await world.follow(base)
    await world.link(base, a, "run", computed=computed)
    await world.follow(world.repo.commit({b: theirs.replace("3", "4")}))
    assert world.marks() == []
    head = world.repo.commit({a: _RUN.replace("return 1", "return 2")})
    await world.link(base, a, "run", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("check", head)], [("check", head)])


@pytest.mark.parametrize("computed", [True, False])
async def test_a_typescript_function_whose_row_names_a_go_file_has_its_callees_followed(
    world, computed
):
    """Fails when a link computed whole reads the ids of its own definition from the index
    alone outside C, C++ and Go: `check` of `web/app.service.ts` and of package `service`
    in `web/app/` share an id, whose row names the Go file, so the index holds no id at the
    link's place and the change of the `helper` it calls is never marked. A computed link,
    which the range finds from the changed callee, is a control."""
    a, b = "web/app.service.ts", "web/app/check.go"
    mine = "export function helper() { return 1; }\n\n"
    mine += "export function check() { return helper(); }\n"
    theirs = "package service\n\nfunc check() { println(3) }\n"
    base = world.repo.commit({a: mine, b: theirs})
    await world.calls(base, (a, "check"), (a, "helper"))
    shared = world.index.holds(await _defined(base, b, "check"))
    assert shared == (await _defined(base, a, "check")).symbol_id
    await world.follow(base)
    await world.link(base, a, "check", computed=computed)
    head = world.repo.commit({a: mine.replace("return 1", "return 2")})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([("helper", head)], head)


def _calls_f(path: str) -> str:
    """`path` as `_READ_FOR_CALLEE` has it: the callee defines `f`, a caller's `run` calls
    it."""
    if path.endswith(".py"):
        return "def f():\n    return 1\n" if "rules" in path else "def run():\n    return f()\n"
    if path in ("web/y.ts", "web/app.ts"):
        return "export function f() { return 1; }\n"
    run = "export function run() { return f(); }\n"
    return f'<script lang="ts">\n{run}</script>\n' if path.endswith(".vue") else run


# (caller, callee, whether the caller's file is read for the callee): it is read where `f`
# has one local name in both files, whether or not a definition there can share its id
# (`_definition_called`)
_READ_FOR_CALLEE = [
    pytest.param("pkg/use.py", "pkg/rules.py", False, id="python"),
    pytest.param("web/x.ts", "web/y.ts", False, id="typescript"),
    pytest.param("web/x.js", "web/y.ts", False, id="javascript"),
    pytest.param("web/Comp.vue", "web/y.ts", False, id="vue"),
    pytest.param("web/y.js", "web/y.ts", True, id="javascript of the module"),
    pytest.param("web/app/x.ts", "web/app.ts", True, id="directory named like the callee"),
]


@pytest.mark.parametrize("computed", [True, False])
@pytest.mark.parametrize(("caller", "callee", "own"), _READ_FOR_CALLEE)
async def test_a_callers_file_is_read_only_where_the_callee_has_its_local_name(
    world, monkeypatch, computed, caller, callee, own
):
    """Fails when the pass reads the file of a caller to tell which definition it calls
    where the callee has another local name there: `f` of `web/y.ts` is `y.f` in
    `web/x.js` and `web/Comp.vue`, as `f` of `pkg/rules.py` is `rules.f` in `pkg/use.py`,
    and only `web/y.js` names it `f`. `web/app/x.ts` is read too, though no definition of
    its own can share the id: its directory, `web/app/`, gives the callee its own local
    name. Fails too when a link outside C, C++ and Go computed whole reads its own file
    although the index holds an id at its place."""
    base = world.repo.commit({caller: _calls_f(caller), callee: _calls_f(callee)})
    await world.calls(base, (caller, "run"), (callee, "f"))
    await world.follow(base)
    await world.link(base, caller, "run", computed=computed)
    read = _parses(monkeypatch)
    head = world.repo.commit({callee: _calls_f(callee).replace("1", "2")})
    await world.follow(head)
    assert world.marks() == [("f", head)]
    read_own = [(head, caller)] if own else []
    assert sorted(read) == sorted([(base, callee), (head, callee), *read_own])


@pytest.mark.parametrize("computed", [True, False])
async def test_two_go_directories_of_one_package_scope_call_their_own_namesakes(world, computed):
    """Fails when a Go caller and its callee count as two packages by their directories
    alone: `a/b/` and `a.b/` have one package scope (`a.b`), so `helper` of the two files
    shares an id, whose row names the other file, and its change there marks the link to
    `run`, which calls the `helper` of its own file."""
    mine, theirs = "a/b/x.go", "a.b/y.go"
    text = "package b\n\nfunc helper() int { return 1 }\n\nfunc run() int { return helper() }\n"
    other = "package b\n\nfunc helper() int { return 3 }\n"
    base = world.repo.commit({mine: text, theirs: other})
    await world.calls(base, (mine, "run"), (mine, "helper"))
    shared = world.index.holds(await _defined(base, theirs, "helper"))
    assert shared == (await _defined(base, mine, "helper")).symbol_id
    await world.follow(base)
    await world.link(base, mine, "run", computed=computed)
    await world.follow(world.repo.commit({theirs: other.replace("return 3", "return 4")}))
    assert world.marks() == []
    head = world.repo.commit({mine: text.replace("return 1", "return 2")})
    await world.link(base, mine, "run", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("helper", head)], [("helper", head)])


@pytest.mark.parametrize("computed", [True, False])
async def test_a_top_level_go_package_is_not_the_namesake_in_a_root_directory(
    world, computed, monkeypatch
):
    """Fails when the repository's top level and a top-level `root/` directory have one Go
    package scope: `helper` of `main.go` and of `root/main.go` then shares an id, whose
    row names `root/main.go`, and the pass reads that file at a change of `main.go` to
    find which `helper` `run` calls. Under the top level's scope `/.main` the two ids
    differ, the callee's row names `main.go`, and that follow reads `main.go` alone."""
    mine, theirs = "main.go", "root/main.go"
    text = "package main\n\nfunc helper() int { return 1 }\n\nfunc run() int { return helper() }\n"
    other = "package main\n\nfunc helper() int { return 3 }\n"
    base = world.repo.commit({mine: text, theirs: other})
    await world.calls(base, (mine, "run"), (mine, "helper"))
    own = await _defined(base, mine, "helper")
    assert world.index.holds(await _defined(base, theirs, "helper")) != own.symbol_id
    assert own.qualified_name == "/.main::helper"
    await world.follow(base)
    await world.link(base, mine, "run", computed=computed)
    await world.follow(world.repo.commit({theirs: other.replace("return 3", "return 4")}))
    assert world.marks() == []
    head = world.repo.commit({mine: text.replace("return 1", "return 2")})
    read = _parses(monkeypatch)
    await world.follow(head)
    assert world.marks() == [("helper", head)]
    assert {path for _commit, path in read} == {mine}


@pytest.mark.parametrize("computed", [True, False])
async def test_a_top_level_lane_file_is_not_the_namesake_in_a_root_directory(world, computed):
    """Fails when a top-level Ruby file and the file of its name in a top-level `root/`
    directory have one scope: `helper` of `app.rb` and of `root/app.rb` then shares an id
    under two local names, whose row names `root/app.rb`, so the pass reads neither file
    for the other and follows the `helper` of `root/` for the link to `run`, which calls
    the one of its own file. A change there marks the link, and a link computed whole
    names the commit of that change, not of the change of its own."""
    mine, theirs = "app.rb", "root/app.rb"
    text = "def helper\n  1\nend\n\ndef run\n  helper\nend\n"
    other = "def helper\n  3\nend\n"
    base = world.repo.commit({mine: text, theirs: other})
    await world.calls(base, (mine, "run"), (mine, "helper"))
    world.index.holds(await _defined(base, theirs, "helper"))
    await world.follow(base)
    await world.link(base, mine, "run", computed=computed)
    await world.follow(world.repo.commit({theirs: other.replace("3", "4")}))
    assert world.marks() == []
    head = world.repo.commit({mine: text.replace("1", "2")})
    await world.link(base, mine, "run", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("helper", head)], [("helper", head)])


@pytest.mark.parametrize("computed", [True, False])
async def test_a_top_level_terraform_read_is_not_the_namesake_in_a_root_directory(world, computed):
    """Fails when the repository's top level and a top-level `root/` directory have one HCL
    scope: `var.region` of `main.tf` and of `root/variables.tf` then share an id under two
    local names, whose row names `root/variables.tf`, so the pass reads neither file for
    the other and follows the `var.region` of `root/` for the link to `aws_s3_bucket.b`,
    which reads the one of its own module. A change there marks the link, and a link
    computed whole names the commit of that change, not of the change of its own. The link
    is written directly: the linker looks a mention up by its last segment (`region`),
    which no HCL name is."""
    region = 'variable "region" {\n  type = string\n}\n'
    mine = region + '\nresource "aws_s3_bucket" "b" {\n  bucket = var.region\n}\n'
    theirs = "root/variables.tf"
    base = world.repo.commit({"main.tf": mine, theirs: region})
    await world.calls(base, ("main.tf", "aws_s3_bucket.b"), ("main.tf", "var.region"))
    world.index.holds(await _defined(base, theirs, "var.region"))
    await world.follow(base)
    await world.link(base, "main.tf", "aws_s3_bucket.b", computed=computed)
    default = '  default = "eu-west-1"\n}'
    await world.follow(world.repo.commit({theirs: region.replace("}", default)}))
    assert world.marks() == []
    head = world.repo.commit({"main.tf": mine.replace("}", default, 1)})
    await world.link(base, "main.tf", "aws_s3_bucket.b", computed=False, mid="late")
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("var.region", head)], [("var.region", head)])


async def test_a_short_budget_leaves_the_loop_room_and_each_c_link_reads_its_own_file(
    world, monkeypatch
):
    """Fails when the files that give C links their own ids are read ahead of the loop that
    computes the links: with eight versions, those reads leave room for one link where the
    pass computes two, and the first pass reads the file of every link. Fails too when a
    link takes its ids from the index alone: the rows of `parse` and `check`, which six
    linked files share with `z.c`, name `z.c`, which no link is in, so no pass finds a
    change. Fails when the links of two files share the read of the calls of one id: with
    room for one call site an id, that read holds the site of the first file only."""
    monkeypatch.setattr(memory_links, "SITES_PER_SYMBOL", 1)
    files = [f"src/a{i}.c" for i in range(6)]
    mine = "static int check(char *s) { return 1; }\n"
    mine += "static int parse(char *s) { return check(s); }\n"
    base = world.repo.commit(dict.fromkeys([*files, "src/z.c"], mine))
    for path in [*files, "src/z.c"]:
        await world.calls(base, (path, "parse"), (path, "check"))
    changed = mine.replace("return 1", "return 2")
    changed = world.repo.commit(dict.fromkeys([*files, "src/z.c"], changed))
    await world.follow(changed)
    for path in files:
        await world.link(base, path, "parse", computed=False)
    head = world.repo.commit({"vendor/x.c": "int x;\n"})
    read = _parses(monkeypatch)
    world.versions = 8
    await world.follow(head)
    assert sum(a["deps_checked_commit"] == head for a in world.links) >= 2
    assert len({path for commit, path in read if commit == head and path in files}) < 6
    passes = 1
    while world.mark != head:
        await world.follow(head)
        passes += 1
        assert passes < 12
    assert [world.marks(i) for i in range(6)] == [[("check", changed)]] * 6


async def test_a_c_link_in_a_file_of_tests_does_not_read_its_file_for_ids(world, monkeypatch):
    """Fails when a C link in a file of tests reads its file for the ids of its definition,
    as for `main`, which many test programs define under one id: the read of their calls
    leaves out every call site in tests."""
    test, prod = "tests/run_parse.c", "src/main.c"
    mine = "static int check(char *s) { return 1; }\nint main() { return check(0); }\n"
    base = world.repo.commit({test: mine, prod: "int main() { return 0; }\n"})
    await world.calls(base, (test, "main"), (test, "check"))
    world.index.holds(await _defined(base, prod, "main"))
    await world.follow(world.repo.commit({test: mine.replace("return 1", "return 2")}))
    await world.link(base, test, "main", computed=False)
    head = world.repo.commit({"vendor/x.c": "int x;\n"})
    read = _parses(monkeypatch)
    await world.follow(head)
    assert (read, world.links[0]["deps_checked_commit"]) == ([], head)


@pytest.mark.parametrize("computed", [True, False])
async def test_a_change_beside_a_version_that_does_not_parse_is_recorded(
    world, monkeypatch, computed
):
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
    await _caller_of_limit(world, computed=computed)
    unread = world.repo.commit({RULES: f"{TWO}# {'far ' * 300}\n"})
    result = await world.follow(unread)
    # not computed, which is not the same as unchanged
    assert (world.mark, world.links[0]["deps_checked_commit"]) == (unread, "")
    assert (world.marks(), result.deps_unparsed) == ([], 1)
    head = world.repo.commit({RULES: THREE})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([("limit", head)], head)


async def test_a_link_whose_anchor_does_not_parse_is_not_computed(world, monkeypatch):
    base = world.repo.commit({RULES: f"{ONE}# {'far ' * 300}\n", USE: CALLER})
    await world.calls(base, (USE, "apply"), (RULES, "limit"))
    await world.follow(base)
    await world.link(base, USE, "apply")
    head = world.repo.commit({RULES: TWO})
    with monkeypatch.context() as patch:
        patch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
        await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([], "")
    await world.follow(world.repo.commit({"pkg/other.py": ONE}))
    assert world.marks() == [("limit", head)]


async def test_a_version_that_did_not_parse_once_is_read_again_at_the_next_head(world, monkeypatch):
    await _caller_of_limit(world)
    changed = world.repo.commit({RULES: f"{TWO}# {'far ' * 300}\n"})
    with monkeypatch.context() as patch:
        patch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
        await world.follow(changed)
    await world.follow(world.repo.commit({"pkg/other.py": ONE}))
    assert world.marks() == [("limit", changed)]
    # nor does a mark outlive a revert when the version before that does not parse
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
    result = await world.follow(world.repo.commit({RULES: ONE}))
    assert (world.marks(), result.deps_cleared) == ([], 1)


async def test_a_class_is_linked_to_what_its_methods_call_and_not_to_its_own_methods(world):
    text = "from pkg.rules import limit\n\n\nclass Use:\n    def a(self, n):\n        return limit(n)\n"
    text += "\n    def b(self, n):\n        return self.a(n)\n"
    base = world.repo.commit({RULES: ONE, USE: text})
    await world.calls(base, (USE, "a"), (RULES, "limit"))
    await world.calls(base, (USE, "b"), (USE, "a"))
    await world.follow(base)
    await world.link(base, USE, "Use")
    head = world.repo.commit({RULES: TWO, USE: text.replace("limit(n)", "limit(n + 1)")})
    await world.follow(head)
    assert world.marks() == [("limit", head)]


async def test_a_change_of_signature_is_found_by_the_id_the_edge_names(world):
    await _caller_of_limit(world)
    first = world.repo.commit({RULES: ONE.replace("(n)", "(n, least=0)")})
    await world.follow(first)
    # neither end of the next range has the id that the edge of the unchanged caller names
    await world.link(first, USE, "apply", mid="late")
    head = world.repo.commit({RULES: ONE.replace("(n)", "(n, most=2)")})
    await world.follow(head)
    assert (world.marks(0), world.marks(1)) == ([("limit", first)], [("limit", head)])


@pytest.mark.parametrize("computed", [True, False])
@pytest.mark.parametrize("folder", ["pkg", "tests"])
async def test_a_function_used_from_everywhere_but_its_tests_marks_nothing(
    world, monkeypatch, computed, folder
):
    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 3)
    await _caller_of_limit(world, computed=computed)
    others = [f"{folder}/use{i}.py" for i in range(2)]
    more = world.repo.commit(dict.fromkeys(others, CALLER))
    for other in others:
        await world.calls(more, (other, "apply"), (RULES, "limit"))
    head = world.repo.commit({RULES: TWO})
    result = await world.follow(head)
    marks = [] if folder == "pkg" else [("limit", head)]
    # counted once, where the range changed it, and not on each link computed whole
    assert (world.marks(), result.deps_hubs) == (marks, int(not marks))
    result = await world.follow(world.repo.commit({"pkg/other.py": ONE}))
    assert result.deps_hubs == 0


@pytest.mark.parametrize("computed", [True, False])
async def test_the_uses_of_a_function_count_under_every_signature_it_had(
    world, monkeypatch, computed
):
    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 3)
    base = world.repo.commit({RULES: ONE, USE: CALLER, "pkg/a.py": CALLER, "pkg/b.py": CALLER})
    for other in ("pkg/a.py", "pkg/b.py"):
        await world.calls(base, (other, "apply"), (RULES, "limit"))
    resigned = world.repo.commit({RULES: ONE.replace("(n)", "(n, least=0)")})
    await world.calls(resigned, (USE, "apply"), (RULES, "limit"))  # its edge alone is new
    await world.follow(resigned)
    await world.link(base, USE, "apply", computed=computed)
    await world.follow(world.repo.commit({RULES: TWO}))
    assert world.marks() == []


@pytest.mark.parametrize("computed", [True, False])
async def test_test_code_is_neither_a_callee_nor_a_caller(world, computed):
    helper, test = "tests/helper.py", "tests/test_use.py"
    base = world.repo.commit({RULES: ONE, USE: CALLER, helper: ONE, test: CALLER})
    await world.calls(base, (USE, "apply"), (helper, "limit"))
    await world.calls(base, (test, "apply"), (RULES, "limit"))
    await world.follow(base)
    await world.link(base, USE, "apply", computed=computed)
    await world.link(base, test, "apply", computed=computed)
    await world.follow(world.repo.commit({RULES: TWO, helper: TWO}))
    assert (world.marks(0), world.marks(1)) == ([], [])


async def test_every_callee_has_room_for_its_callers(world):
    callees = [f"callee{i:03}" for i in range(110)]
    world.index.edges = [
        {"to_symbol_id": c, "from_symbol_id": f"{c}-{n}", "path": "a.py"}
        for c in callees
        for n in range(100)
    ]
    edges, full = await memory_links.one_hop("o", CNS, callees, direction="callers")
    assert (len(edges), full, world.index.reads) == (11_000, set(), ["edges"] * 2)
    world.index.edges += [{**e, "from_symbol_id": e["from_symbol_id"] + "b"} for e in edges[:101]]
    assert (await memory_links.one_hop("o", CNS, callees, direction="callers"))[1] == {callees[0]}


@pytest.mark.parametrize("computed", [True, False])
async def test_a_pass_that_may_read_no_more_resumes_where_it_stopped(world, computed):
    names = [f"pkg/r{i}.py" for i in range(6)]
    uses = [f"pkg/u{i}.py" for i in range(6)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | dict.fromkeys(uses, CALLER))
    await world.follow(base)
    for name, use in zip(names, uses, strict=True):
        await world.calls(base, (use, "apply"), (name, "limit"))
        await world.link(base, use, "apply", computed=computed)
    head = world.repo.commit(dict.fromkeys(names, TWO))
    world.versions = 8
    passes = marked = 0
    while world.mark != head:
        marked += (await world.follow(head)).deps_marked
        passes += 1
        assert passes < 12
    assert passes > 1 and marked == 6
    assert [world.marks(i) for i in range(6)] == [[("limit", head)]] * 6
    await world.follow(head)
    assert world.index.reads == ["state"]


async def test_a_pass_that_found_enough_changed_callees_resumes_inside_their_file(
    world, monkeypatch
):
    monkeypatch.setattr(code_link_deps, "CALLEES", 2)
    names = [f"limit{i}" for i in range(5)]
    one = "\n\n".join(ONE.replace("limit", name) for name in names)
    calls = " + ".join(f"{name}(n)" for name in names)
    use = f"from pkg.rules import {', '.join(names)}\n\n\ndef apply(n):\n    return {calls}\n"
    base = world.repo.commit({RULES: one, USE: use})
    for name in names:
        await world.calls(base, (USE, "apply"), (RULES, name))
    await world.follow(base)
    await world.link(base, USE, "apply")
    head = world.repo.commit({RULES: one.replace("> 1", "> 2")})
    marked = []
    while world.mark != head:
        marked.append((await world.follow(head)).deps_marked)
        assert len(marked) < 6
    assert marked == [2, 2, 1]
    assert sorted(world.marks()) == [(name, head) for name in names]


async def test_a_pass_is_bounded_over_links_that_cannot_be_computed(world, monkeypatch):
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
    names = [f"pkg/r{i}.py" for i in range(6)]
    uses = [f"pkg/u{i}.py" for i in range(6)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | dict.fromkeys(uses, CALLER))
    for name, use in zip(names, uses, strict=True):
        await world.calls(base, (use, "apply"), (name, "limit"))
        await world.link(base, use, "apply", computed=False)
    head = world.repo.commit(dict.fromkeys(names[:5], f"{TWO}# {'far ' * 300}\n") | {names[5]: TWO})
    world.versions = 4
    unparsed = []
    while world.mark != head:
        unparsed.append((await world.follow(head)).deps_unparsed)
        assert len(unparsed) < 12
    assert unparsed == [1, 1, 1, 1, 1, 0]
    assert [a["deps_checked_commit"] for a in world.links] == [""] * 5 + [head]
    assert world.marks(5) == [("limit", head)]


async def test_a_pass_may_stop_between_two_memories_of_one_file(world):
    commits = [world.repo.commit({RULES: ONE, USE: f"# {i}\n{CALLER}"}) for i in range(6)]
    await world.calls(commits[0], (USE, "apply"), (RULES, "limit"))
    for i, commit in enumerate(commits):
        await world.link(commit, USE, "apply", computed=False, mid=f"m{i}")
    head = world.repo.commit({RULES: TWO})
    world.versions = 4
    passes = 0
    while world.mark != head:
        await world.follow(head)
        passes += 1
        assert passes < 12
    assert passes > 1
    assert [world.marks(i) for i in range(6)] == [[("limit", head)]] * 6


async def test_a_cut_pass_finishes_the_head_it_was_at_before_the_next(world):
    names = [f"pkg/r{i}.py" for i in range(4)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    first = world.repo.commit(dict.fromkeys(names, TWO))
    world.versions = 4
    await world.follow(first)
    assert world.mark == base and 0 < len(world.marks()) < 4
    world.versions = 256
    second = world.repo.commit({names[0]: THREE})
    await world.follow(second)
    assert world.mark == second
    assert world.marks() == [("limit", first)] * 4


async def test_a_callee_that_two_ranges_of_a_pass_read_counts_once_as_cut(world, monkeypatch):
    """Fails when each read of callers counts the symbols whose call sites fill its room:
    the pass that finishes a cut range and follows the next one reads `limit` of the last
    file in both, with room for one call site, and counts it twice."""
    monkeypatch.setattr(memory_links, "SITES_PER_SYMBOL", 1)
    names = [f"pkg/r{i}.py" for i in range(4)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    world.versions = 4
    await world.follow(world.repo.commit(dict.fromkeys(names, TWO)))
    world.versions = 256
    result = await world.follow(world.repo.commit({names[-1]: THREE}))
    read = [symbol_id for ids in world.index.asked for symbol_id in ids]
    assert len(set(read)) < len(read)
    assert result.deps_cut == len(set(read))


@pytest.mark.parametrize("computed", [True, False])
async def test_a_link_whose_anchor_the_mirror_lost_is_left_uncomputed(world, computed):
    base = await _caller_of_limit(world, computed=computed)
    await world.link(base, USE, "apply", computed=computed, mid="lost")
    world.links[1]["anchored_commit"] = "0" * 40
    head = world.repo.commit({RULES: TWO})
    await world.follow(head)
    assert (world.mark, world.marks(0), world.marks(1)) == (head, [("limit", head)], [])
    assert world.links[1]["deps_checked_commit"] == ""


@pytest.mark.parametrize("computed", [True, False])
async def test_a_link_is_left_uncomputed_when_git_cannot_say_what_a_file_was_named(
    world, monkeypatch, computed
):
    await _caller_of_limit(world, computed=computed)

    async def unknown(*_: Any) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(memory_links, "renamed_from", unknown)
        moved = await _moved(world, TWO)
        await world.follow(moved)
    assert (world.mark, world.marks(), world.links[0]["deps_checked_commit"]) == (moved, [], "")
    await world.follow(world.repo.commit({"pkg/other.py": ONE}))
    assert world.marks() == [("limit", moved)]


@pytest.mark.parametrize("whole", [False, True], ids=["range", "whole"])
async def test_a_mark_from_before_its_link_was_anchored_again_stands(world, whole):
    """As after the pass revised the memory's text for a rename: the text at the new anchor
    is the changed one."""
    await _caller_of_limit(world)
    changed = world.repo.commit({RULES: TWO})
    await world.follow(changed)
    anchored = world.repo.commit({"pkg/other.py": ONE})
    await world.follow(anchored)
    world.links[0]["anchored_commit"] = anchored
    if whole:
        world.links[0]["deps_checked_commit"] = ""
    else:
        await world.follow(world.repo.commit({RULES: THREE}))
    await world.follow(world.repo.commit({RULES: TWO, "pkg/other.py": TWO}))
    assert world.marks() == [("limit", changed)]


async def test_a_link_anchored_again_keeps_its_count_when_a_callee_is_as_it_was_there(world):
    names = [f"pkg/r{i}.py" for i in range(7)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    changed = world.repo.commit(dict.fromkeys(names, TWO))
    await world.follow(changed)
    named = world.links[0]["deps_changed"]
    world.links[0]["anchored_commit"] = changed
    for text in (THREE, TWO):
        result = await world.follow(world.repo.commit({names[0]: text}))
        assert result.deps_cleared == 0
        assert (world.links[0]["deps_changed"], world.links[0]["deps_more"]) == (named, 2)


async def test_a_link_never_computed_names_no_change_its_memory_was_confirmed_after(world):
    await _caller_of_limit(world, computed=False)
    world.repo.commit({RULES: TWO})
    committed = int(git(world.repo.root, "log", "-1", "--format=%ct"))
    world.heads["m"]["confirmed_at"] = to_naive_utc(datetime.fromtimestamp(committed + 1, UTC))
    head = world.repo.commit({"pkg/other.py": ONE})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([], head)


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside_a_kept_version"])
async def test_a_link_never_computed_reads_the_confirmation_of_its_own_row(world, beside):
    """A person's kept version of the memory, in the shadow with another text, was
    confirmed after the change, and the shared row was not: the shared row's link names
    the change, whether the kept version's head is read beside its own or not."""
    await _caller_of_limit(world, computed=False)
    changed = world.repo.commit({RULES: TWO})
    committed = int(git(world.repo.root, "log", "-1", "--format=%ct"))
    if beside:
        said = to_naive_utc(datetime.fromtimestamp(committed + 1, UTC))
        world.kept.append(
            {"mid": "m", "sha": "t", "namespace": "agent-a~derived", "confirmed_at": said}
            | _writer("m")
        )
    head = world.repo.commit({"pkg/other.py": ONE})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([("limit", changed)], head)


async def test_only_the_newest_changed_callees_are_named_and_the_rest_counted(world):
    names = [f"pkg/r{i}.py" for i in range(7)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    first = world.repo.commit(dict.fromkeys(names, TWO))
    await world.follow(first)
    named = world.links[0]["deps_changed"]
    assert [(m["path"], m["commit"]) for m in named] == [(name, first) for name in names[:5]]
    assert world.links[0]["deps_more"] == 2
    # a callee that is only counted counts once however often it changes, and leaves the
    # count with its change; one named keeps its place, its commit and its time
    await world.follow(world.repo.commit({names[6]: THREE}))
    assert (world.links[0]["deps_more"], world.links[0]["deps_changed"]) == (2, named)
    await world.follow(world.repo.commit({names[6]: ONE}))
    assert (world.links[0]["deps_more"], world.links[0]["deps_changed"]) == (1, named)


async def test_a_counted_callee_is_named_once_a_revert_takes_a_named_one_away(world):
    names = [f"pkg/r{i}.py" for i in range(7)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    changed = world.repo.commit(dict.fromkeys(names, TWO))
    await world.follow(changed)
    for reverted, more in ((names[:1], 1), (names[1:5], 0)):
        result = await world.follow(world.repo.commit(dict.fromkeys(reverted, ONE)))
        assert (result.deps_cleared, world.links[0]["deps_more"]) == (len(reverted), more)
    left = [(m["path"], m["commit"]) for m in world.links[0]["deps_changed"]]
    assert left == [(name, changed) for name in names[5:]]


async def test_one_more_changed_callee_takes_one_place_and_those_only_counted_none(world):
    names = [f"pkg/r{i}.py" for i in range(7)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    await world.follow(world.repo.commit(dict.fromkeys(names[1:], TWO)))
    named = world.links[0]["deps_changed"]
    assert ([m["path"] for m in named], world.links[0]["deps_more"]) == (names[1:6], 1)
    head = world.repo.commit({names[0]: TWO})
    await world.follow(head)
    newest, *others = world.links[0]["deps_changed"]
    assert (newest["path"], newest["commit"]) == (names[0], head)
    assert (others, world.links[0]["deps_more"]) == (named[:4], 2)


async def test_a_link_computed_whole_names_the_callees_with_the_newest_commits(world):
    names = [f"pkg/r{i}.py" for i in range(6)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply", computed=False)
    commits = [world.repo.commit({name: TWO}) for name in names]
    await world.follow(commits[-1])
    named = [(m["path"], m["commit"]) for m in world.links[0]["deps_changed"]]
    assert named == list(zip(names, commits, strict=True))[:0:-1]
    assert world.links[0]["deps_more"] == 1


@pytest.mark.parametrize("whole", [False, True], ids=["a pass each", "computed whole"])
async def test_the_answered_mark_with_the_oldest_commit_gives_its_place_to_a_new_one(world, whole):
    names = [f"pkg/r{i}.py" for i in range(6)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply", computed=not whole)
    commits = []
    for name in names[:5]:
        commits.append(world.repo.commit({name: TWO}))
        if not whole:
            await world.follow(commits[-1])
    await world.follow(commits[-1])
    assert len(world.marks()) == 5
    for m in world.links[0]["deps_changed"]:
        m["at"] -= timedelta(seconds=2)
    world.heads["m"]["confirmed_at"] = naive_utc_now() - timedelta(seconds=1)
    commits.append(world.repo.commit({names[5]: TWO}))
    await world.follow(commits[-1])
    assert world.marks() == [("limit", commits[-1])]
    world.heads["m"]["confirmed_at"] = None
    assert world.marks() == [("limit", commit) for commit in commits[:0:-1]]


async def test_a_range_a_cut_pass_reads_again_counts_no_callee_twice(world, monkeypatch):
    names = [f"pkg/r{i}.py" for i in range(7)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    head = world.repo.commit(dict.fromkeys(names, TWO))

    async def cut(*_: Any) -> None:
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(store, "deps_unchecked", cut)  # the marks are written, the head is not
        for _ in range(2):
            await world.follow(head, errors=1)
    assert world.mark == base
    await world.follow(head)
    assert (world.mark, world.links[0]["deps_more"]) == (head, 2)
    assert world.marks() == [("limit", head)] * 5


async def test_a_rewritten_history_has_every_link_computed_whole_again(world):
    other = "pkg/other.py"
    base = world.repo.commit({RULES: ONE, other: ONE, USE: CALLER})
    await world.calls(base, (USE, "apply"), (RULES, "limit"))
    await world.calls(base, (USE, "apply"), (other, "limit"))
    await world.follow(base)
    await world.link(base, USE, "apply")
    dropped = world.repo.commit({RULES: TWO})
    await world.follow(dropped)
    assert world.marks() == [("limit", dropped)]
    git(world.repo.root, "checkout", "-q", "--orphan", "rewritten")
    head = world.repo.commit({RULES: ONE, other: TWO})  # puts one change back, makes another
    result = await world.follow(head)
    (mark,) = world.links[0]["deps_changed"]
    assert (world.mark, mark["path"], mark["commit"]) == (head, other, head)
    assert world.links[0]["deps_checked_commit"] == head
    assert [s for s in result.skipped if dropped[:12] in s] == result.skipped != []
    assert (result.deps_marked, result.deps_cleared) == (1, 1)


async def test_a_rewrite_computes_the_links_a_cut_pass_had_done_already(world, monkeypatch):
    monkeypatch.setattr(code_link_deps, "BACKFILL", 1)
    uses = ["pkg/u0.py", "pkg/u1.py"]
    base = world.repo.commit({RULES: ONE} | dict.fromkeys(uses, CALLER))
    for use in uses:
        await world.calls(base, (use, "apply"), (RULES, "limit"))
        await world.link(base, use, "apply", computed=False)
    await world.follow(base)  # stops past the first link
    assert [a["deps_checked_commit"] for a in world.links] == [base, ""]
    git(world.repo.root, "checkout", "-q", "--orphan", "rewritten")
    head = world.repo.commit({RULES: TWO})
    for _ in range(3):
        await world.follow(head)
    assert (world.mark, world.marks(0), world.marks(1)) == (head, *[[("limit", head)]] * 2)


@pytest.mark.parametrize("computed", [True, False], ids=["range", "backfill"])
async def test_nothing_a_cut_pass_wrote_outlives_a_rewrite_that_took_its_head(world, computed):
    names = [f"pkg/r{i}.py" for i in range(4)]
    uses = [f"pkg/u{i}.py" for i in range(4)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | dict.fromkeys(uses, CALLER))
    if computed:
        await world.follow(base)
    for name, use in zip(names, uses, strict=True):
        await world.calls(base, (use, "apply"), (name, "limit"))
        await world.link(base, use, "apply", computed=computed)
    gone = world.repo.commit(dict.fromkeys(names, TWO))
    world.versions = 4
    marked = (await world.follow(gone)).deps_marked
    assert 0 < marked < 4 and world.mark != gone
    assert [world.marks(i) for i in range(marked)] == [[("limit", gone)]] * marked
    git(world.repo.root, "checkout", "-q", "-B", "main", base)
    head = world.repo.commit({names[0]: THREE})
    git(world.repo.root, "reflog", "expire", "--expire=now", "--all")
    git(world.repo.root, "prune", "--expire=now")
    assert not await memory_links.has_commit("o", CNS, gone)
    world.versions = 256
    result = await world.follow(head)
    assert [world.marks(i) for i in range(4)] == [[("limit", head)], [], [], []]
    assert {a["deps_checked_commit"] for a in world.links} == {world.mark} == {head}
    assert (result.deps_marked, result.deps_cleared) == (1, marked - 1)
    assert [gone[:12] in s for s in result.skipped] == [True]


async def test_a_range_git_fails_to_read_is_read_by_the_next_pass(world, monkeypatch):
    base = await _caller_of_limit(world)
    head = world.repo.commit({RULES: TWO})

    async def unread(*_: str) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(memory_links, "kept_paths", unread)
        await world.follow(head, errors=1)
    assert (world.mark, world.marks()) == (base, [])
    await world.follow(head)
    assert world.marks() == [("limit", head)]
