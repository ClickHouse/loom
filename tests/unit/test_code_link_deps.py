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


async def _defined(commit: str, path: str, name: str) -> Definition:
    """The first overload of `name` in `path`."""
    file = await memory_links.parsed("o", CNS, commit, path)
    assert file is not None
    return next(d for d in file.defs if d.name == name)


class _Index(_State):
    """The definitions, edges and state of `loom.code_*` that a pass reads. An edge names
    the id its callee had when its caller was indexed, and an id two files share holds the
    file indexed last, as a merged row does."""

    def __init__(self) -> None:
        super().__init__()
        self.defs: dict[str, Definition] = {}  # symbol id -> definition
        self.edges: list[dict[str, Any]] = []
        self.reads: list[str] = []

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
        production_only: bool, **_: Any,
    ) -> list[dict[str, Any]]:  # fmt: skip
        self.reads.append("edges")
        of = "to_symbol_id" if direction == "callers" else "from_symbol_id"
        rows = sorted(
            (
                e
                for e in self.edges
                if e[of] in ids and not (production_only and is_test_path(e["path"]))
            ),
            key=lambda e: e[of],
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


class _World:
    """A repository, its index and the links of its memories, followed a pass at a time."""

    def __init__(self, repo: _Repo, index: _Index) -> None:
        self.repo, self.index = repo, index
        self.links: list[store.LinkRow] = []
        self.heads: dict[str, dict[str, Any]] = {}
        self.heads_read: list[str] = []
        self.versions = 256

    async def link(
        self, commit: str, path: str, name: str, *, computed: bool = True, mid: str = "m"
    ) -> None:
        """A memory written at `commit` about `name` of `path`."""
        d = await _defined(commit, path, name)
        self.heads.setdefault(mid, {"mid": mid, "sha": "s"})
        self.links.append(
            store.link_row(
                org="o",
                code_namespace=CNS,
                memory_id=mid,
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

    async def memory_heads(self, org: str, ids: Sequence[str]) -> list[dict[str, Any]]:
        self.heads_read += ids
        return [self.heads[i] for i in ids if i in self.heads]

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
    for name in ("for_paths", "memory_heads", "deps_unchecked", "write_deps"):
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
    assert (world.marks(), bool(result.deps_hubs)) == (marks, not marks)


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
    assert (len(edges), full, world.index.reads) == (11_000, 0, ["edges"] * 2)
    world.index.edges += [{**e, "from_symbol_id": e["from_symbol_id"] + "b"} for e in edges[:101]]
    assert (await memory_links.one_hop("o", CNS, callees, direction="callers"))[1] == 1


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


async def test_a_link_whose_anchor_the_mirror_lost_stays_uncomputed(world):
    base = await _caller_of_limit(world, computed=False)
    await world.link(base, USE, "apply", computed=False, mid="lost")
    world.links[1]["anchored_commit"] = "0" * 40
    head = world.repo.commit({RULES: TWO})
    await world.follow(head)
    assert (world.mark, world.marks(0), world.marks(1)) == (head, [("limit", head)], [])
    assert world.links[1]["deps_checked_commit"] == ""


async def test_a_link_never_computed_names_no_change_its_memory_was_confirmed_after(world):
    await _caller_of_limit(world, computed=False)
    world.repo.commit({RULES: TWO})
    committed = int(git(world.repo.root, "log", "-1", "--format=%ct"))
    world.heads["m"]["confirmed_at"] = to_naive_utc(datetime.fromtimestamp(committed + 1, UTC))
    head = world.repo.commit({"pkg/other.py": ONE})
    await world.follow(head)
    assert (world.marks(), world.links[0]["deps_checked_commit"]) == ([], head)


async def test_only_the_newest_changed_callees_are_named_and_the_rest_counted(world):
    names = [f"pkg/r{i}.py" for i in range(7)]
    base = world.repo.commit(dict.fromkeys(names, ONE) | {USE: CALLER})
    await world.follow(base)
    for name in names:
        await world.calls(base, (USE, "apply"), (name, "limit"))
    await world.link(base, USE, "apply")
    await world.follow(world.repo.commit(dict.fromkeys(names, TWO)))
    assert [m["path"] for m in world.links[0]["deps_changed"]] == names[:5]
    assert world.links[0]["deps_more"] == 2


async def test_a_rewritten_history_is_named_and_followed_from_its_new_head(world):
    base = await _caller_of_limit(world)
    git(world.repo.root, "checkout", "-q", "--orphan", "rewritten")
    head = world.repo.commit({RULES: TWO})
    result = await world.follow(head)
    assert (world.mark, world.marks()) == (head, [])
    assert [s for s in result.skipped if base[:12] in s] == result.skipped != []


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
