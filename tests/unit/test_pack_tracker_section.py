"""The PR pack's `qa` section: open issues naming the
touched functions and the PR's own QA line, read live from the tracker namespace
bound to the code namespace; absent when unbound, restricted (a code
namespace's cache must never hold a restricted tracker namespace's rows), or
unavailable. A binding on Loom's store answers each caller from its own reach: a pack
leaves its rows out, and a review brief serves them to its caller, is not stored and reads
no stored brief."""

from __future__ import annotations

import json
from typing import Any

import pytest

import server.code.app.index.packs as packs
import server.identity.app.namespace_classification as ncls
import server.tracker.app.binding as binding
from server.code.app import review_brief as brief
from server.code.app import symbol_history
from server.code.app.index import review_brief as rb
from server.code.app.index import review_brief_build
from server.core.field_classes import Declaration
from server.observability import degradations
from server.settings import settings
from server.tracker.domain.contract import REL_BACKPORT_OF
from server.tracker.domain.errors import TrackerUnavailable
from tests.unit import _tracker_loom as tl
from tests.unit._field_class_world import classed_world

ORG, NS, QA = "clickhouse", "code-clickhouse", "tracker-clickhouse"
REPO = "ClickHouse/ClickHouse"
SYMS = [
    {"qualified_name": "DB::MergeTreeData::loadDataParts", "path": "src/x.cpp", "symbol_id": "s1"},
    {"qualified_name": "DB::get", "path": "src/x.cpp", "symbol_id": "s2"},
]


class _Source:
    on_loom = False  # an external binding: every reader of the code namespace reads alike

    def __init__(self, *, issues=None, pr=None, down=False) -> None:
        self.issues, self.pr, self.down = issues or [], pr, down
        self.naming_calls: list[list[str]] = []
        self.reads_loom_calls = 0

    async def reads_loom(self) -> bool:
        self.reads_loom_calls += 1
        return self.on_loom

    async def open_issues_naming(self, org, ns, tokens, *, limit=5):
        if self.down:
            raise TrackerUnavailable("OPEN")
        self.naming_calls.append(list(tokens))
        return list(self.issues)

    async def items_by_number(self, org, ns, nums):
        return {n: self.pr for n in nums if self.pr}

    async def edges_from(self, org, ns, refs, rels=None):
        edges = [
            {
                "src_ref": f"{REPO}#77",
                "rel_type": "fixes",
                "dst_ref": f"{REPO}#12",
                "direction": "out",
            },
            {
                "src_ref": f"{REPO}#77",
                "rel_type": REL_BACKPORT_OF,
                "dst_ref": f"{REPO}#90",
                "direction": "in",
            },
        ]
        # the store reads only the relations asked for (`rel_type IN {rels}`)
        return [e for e in edges if not rels or e["rel_type"] in rels]


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(binding, "tracker_namespace_for", lambda org, ns: QA if ns == NS else "")
    state: dict[str, Any] = {"restricted": False}

    async def _restricted(org, ns):
        return bool(state["restricted"])

    monkeypatch.setattr(ncls, "is_restricted", _restricted)
    holder: dict[str, Any] = {}
    import server.tracker.store.source as qs

    monkeypatch.setattr(qs, "TrackerSource", lambda org, ns: holder["src"])

    def _use(src: _Source, *, restricted: bool = False) -> _Source:
        holder["src"] = src
        state["restricted"] = restricted
        return src

    return _use


@pytest.mark.asyncio
async def test_section_renders_pr_line_and_open_issues_naming_frames(wired) -> None:
    src = wired(
        _Source(
            issues=[
                {
                    "number": 300,
                    "title": "Crash in loadDataParts on restart",
                    "severity_level": "critical",
                    "bisect_outcome": "CONVERGED",
                }
            ],
            pr={
                "repo": REPO,
                "number": 77,
                "is_pr": 1,
                "has_test": 0,
                "ci_result": "success",
                "reviewers": [],
                "labels": [],
            },
        )
    )
    lines = await packs._tracker_lines(ORG, NS, 77, SYMS)
    assert lines[:2] == ["", packs.SECTION_HEADERS["qa"]]
    assert lines[2] == "- [tracker] #77: adds no test; CI success; fixes #12; backported by #90."
    assert lines[3] == "- open #300 [critical, bisect CONVERGED]: Crash in loadDataParts on restart"
    assert src.naming_calls == [["loadDataParts"]]  # `get` is generic, never a token
    pack = "\n".join(["# PR #77: t", *lines, "", "## Changed files", "- src/x.cpp"])
    assert packs.filter_sections(pack, ["qa"]).count("## ") == 1


@pytest.mark.asyncio
async def test_section_is_absent_when_unbound_restricted_unavailable_or_empty(wired) -> None:
    src = wired(_Source(issues=[{"number": 1, "title": "t"}]))
    assert await packs._tracker_lines(ORG, "code-other", 77, SYMS) == []
    wired(src, restricted=True)
    assert await packs._tracker_lines(ORG, NS, 77, SYMS) == [] and src.naming_calls == []
    wired(_Source(down=True))
    assert await packs._tracker_lines(ORG, NS, 77, SYMS) == []
    wired(_Source(issues=[], pr=None))
    assert await packs._tracker_lines(ORG, NS, 0, SYMS) == []


CODE = "code-team"  # the code namespace bound to the binding on Loom's store


def _pr_of_team(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """PR 42 to a caller who views the read namespace `team`, nothing to any other."""
    if "'pr' AS kind" not in sql or "team" not in params["lg_ns_all"]:
        return []
    return [{"kind": "pr", "source_id": f"{tl.REPO}#42", "pr_number": 42, "has_test": 0}]


@pytest.fixture
def on_loom(monkeypatch: pytest.MonkeyPatch) -> tl.LoomGate:
    tl.bind(monkeypatch)
    tl.reach(monkeypatch, {"team": True})
    monkeypatch.setattr(binding, "tracker_namespace_for", lambda org, ns: tl.NAMESPACE)
    fix = {
        "src_ref": f"{tl.REPO}#42",
        "rel_type": "fixes",
        "dst_ref": f"{tl.REPO}#12",
        "direction": "out",
    }
    return tl.install(monkeypatch, tl.LoomGate(respond=_pr_of_team, edge_rows=[fix]))


def _inputs() -> rb.BriefInputs:
    """A build's inputs for PR 42 of the code namespace bound to the binding."""
    return rb.BriefInputs(
        org=tl.ORG,
        ns=CODE,
        pr_number=42,
        merge_sha="m" * 40,
        title="t",
        changed_paths=[],
        diff="",
        diff_unread=False,
    )


async def test_a_pack_reads_nothing_of_a_binding_on_loom_s_store(on_loom: tl.LoomGate) -> None:
    """Its rows are each caller's own, which a stored pack never holds: the pack leaves its
    tracker section out with no read, and a caller's read gets them as `caller` rows."""
    assert await packs.tracker_on_loom_store(tl.ORG, CODE)
    assert await packs._tracker_lines(tl.ORG, CODE, 42, SYMS) == []
    assert on_loom.statements == [] and on_loom.edge_calls == []
    status, rows = await packs.tracker_section_rows(tl.ORG, CODE, 42, SYMS)
    assert status == "caller" and [r["line"] for r in rows] == [
        "[tracker] #42: adds no test; fixes #12."
    ]


async def test_the_ingest_builds_no_brief_for_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brief's tracker, history and blame sections read the binding under the caller's
    reach, so one built with no caller is never stored: the commit step gets no builder,
    and the brief is built on read."""
    from types import SimpleNamespace

    from server.code.app.index import pass_stream
    from server.code.app.index.pass_budget import CodeIngestResult

    async def no_denylist(*args: Any) -> None:
        return None

    monkeypatch.setattr(settings, "code_context_description_enabled", False)
    monkeypatch.setattr("server.code.app.index.denylist.load_denylist", no_denylist)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: object())

    async def prepared(bound: str) -> dict[str, Any]:
        monkeypatch.setattr(binding, "tracker_namespace_for", lambda org, ns: bound)
        cfg = SimpleNamespace(
            org=tl.ORG, namespace=CODE, path_prefixes=(), embed_reuse_from=None, git_dir="/x"
        )
        stream = pass_stream.CommitStream(cfg, None, "head", "base", ["sha"], CodeIngestResult())
        return await stream._prepare()

    assert (await prepared(tl.NAMESPACE))["build_brief"] is None
    assert (await prepared(""))["build_brief"] is not None
    _links_unread(monkeypatch)  # which tracker the namespace is bound to is not known
    assert (await prepared(""))["build_brief"] is None
    assert on_loom.statements == []


@pytest.mark.usefixtures("on_loom")
async def test_a_review_brief_serves_its_caller_the_rows_and_is_never_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each caller reads the binding under its own reach; a brief that read it is never
    stored, so no later reader is served another caller's rows."""

    async def build() -> tuple[dict[str, Any], list[str]]:
        with degradations.unit():
            tracker = await review_brief_build._tracker_section(_inputs(), SYMS, None)
            payload: dict[str, Any] = {"sections": {"tracker": tracker}}
            # the build's store rule: a brief is stored only when nothing holds it back
            return tracker, review_brief_build.mark_held_back(payload)

    tracker, held = await build()
    assert tracker["status"] == rb.SERVED and [r["number"] for r in tracker["rows"]] == [42]
    assert held
    tl.reach(monkeypatch, {})  # a caller who cannot view `team`
    tracker, held = await build()
    assert tracker["status"] == rb.EMPTY and tracker["rows"] == [] and held


def _reads_no_read_namespace(mp: pytest.MonkeyPatch) -> None:
    tl.reach(mp, {})


def _a_field_class_is_hidden(mp: pytest.MonkeyPatch) -> None:
    classed_world(mp, [Declaration("team", "contact", "contact", "facet:plans/r1")])


def _a_spec_that_does_not_parse(mp: pytest.MonkeyPatch) -> None:
    tl.bind(mp, tl.loom_row(raw_spec='{"read_namespaces": []}'))


# The requests the binding refuses: a field class hidden in a read namespace, and a spec that
# does not parse.
REFUSED = [
    pytest.param(_a_field_class_is_hidden, id="a_field_class_is_hidden"),
    pytest.param(_a_spec_that_does_not_parse, id="a_spec_that_does_not_parse"),
]
REQUESTS = [
    pytest.param(None, id="reads_the_namespace"),
    pytest.param(_reads_no_read_namespace, id="reads_no_read_namespace"),
    *REFUSED,
]


class _Briefs:
    """A code namespace's stored brief of PR 42 at payload version `v`, whose tracker
    section holds an open issue's title; `reads` keeps each point read."""

    def __init__(self, v: int = rb.PAYLOAD_VERSION, *, is_open: bool = False) -> None:
        issue = {"kind": "open_issue", "number": 7, "title": "an issue title"}
        tracker = rb.section(rb.SERVED, verdict="record", rows=[issue])
        self.payload: dict[str, Any] = {"v": v, "pr_number": 42, "sections": {"tracker": tracker}}
        self.payload.update({"overlay": True} if is_open else {"merge_sha": "m" * 40})
        self.reads: list[tuple[int, str]] = []

    async def review_brief(self, org: str, ns: str, *, pr_number: int, merge_sha: str) -> Any:
        self.reads.append((pr_number, merge_sha))
        return {"payload": json.dumps(self.payload)}


def _links_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process holds no read of the tracker links, and its read of them fails on a
    connected client."""
    from types import SimpleNamespace

    from server.code.app import reads
    from server.core import ch

    class _Unread:
        async def state_values_for_keys(self, keys: list[str]) -> Any:
            raise RuntimeError("the links were not read")

    for name in ("_OVERRIDES", "_BRANCH_OF", "_OVERRIDES_AT"):
        monkeypatch.setattr(binding, name, getattr(binding, name))  # set back after the case
    binding.reset_overrides_for_tests()
    monkeypatch.setattr(ch, "get_client", lambda: SimpleNamespace(_client=object()))
    monkeypatch.setattr(reads, "code_index", lambda: _Unread())


async def _read(repo: Any, org: str, ns: str, *, is_open: bool = False) -> Any:
    """What `code.review_brief` serves of PR 42: merged at `m…`, or open at the head `h…`."""
    return await brief._payload_for(
        repo,
        org,
        ns,
        pr_number=42,
        merge_sha="" if is_open else "m" * 40,
        is_open=is_open,
        head_sha="h" * 40 if is_open else "",
        store=True,
        history_at_merge=False,
    )


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each build `_payload_for` asks for, answered as a PR nobody knows."""
    asked: list[dict[str, Any]] = []

    async def build_at(repo: Any, org: str, ns: str, **kw: Any) -> Any:
        asked.append(kw)
        return brief._Served(None, "missing")

    monkeypatch.setattr(brief, "_build_at", build_at)
    return asked


@pytest.mark.parametrize("request_of", REQUESTS)
@pytest.mark.parametrize(
    "v", [rb.PAYLOAD_VERSION, rb.PAYLOAD_VERSION - 1], ids=["current", "older"]
)
@pytest.mark.parametrize("is_open", [False, True], ids=["merged", "open"])
async def test_a_review_brief_reads_no_stored_brief_over_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate,
    monkeypatch: pytest.MonkeyPatch,
    builds: list[dict[str, Any]],
    request_of: Any,
    v: int,
    is_open: bool,
) -> None:
    """A brief's tracker, history and blame sections answer each caller from what it reads
    of the binding, so no call reads a stored one: every call builds, for a merged and an
    open PR alike, whatever the request reads of the binding."""
    if request_of is not None:
        request_of(monkeypatch)
    repo = _Briefs(v, is_open=is_open)
    served = await _read(repo, tl.ORG, CODE, is_open=is_open)
    assert repo.reads == [] and served == brief._Served(None, "missing")
    sha = "h" * 40 if is_open else "m" * 40
    assert builds == [
        {"is_open": is_open, "pr_number": 42, "sha": sha, "store": True, "history_at_merge": False}
    ]
    assert on_loom.statements == [] and on_loom.edge_calls == []


@pytest.mark.usefixtures("on_loom")
async def test_a_store_check_that_fails_builds_the_brief(
    monkeypatch: pytest.MonkeyPatch, builds: list[dict[str, Any]]
) -> None:
    """A store check that raises is a miss: the stored brief stays unread and the build answers."""

    async def unread(org: str, ns: str) -> bool:
        raise RuntimeError("the binding was not read")

    monkeypatch.setattr(packs, "tracker_on_loom_store", unread)
    repo = _Briefs()
    served = await _read(repo, tl.ORG, CODE)
    assert repo.reads == [] and served.source == "missing" and len(builds) == 1


async def test_a_brief_reads_no_stored_brief_over_loom_s_store_with_tracker_reads_off(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch, builds: list[dict[str, Any]]
) -> None:
    """With tracker reads switched off the store check answers Loom's store: the stored
    brief stays unread and one build is asked for."""
    monkeypatch.setattr(settings, "tracker_live_serve", False)
    assert await packs.tracker_on_loom_store(tl.ORG, CODE)
    repo = _Briefs()
    served = await _read(repo, tl.ORG, CODE)
    assert repo.reads == [] and served.source == "missing" and len(builds) == 1
    assert on_loom.statements == [] and on_loom.edge_calls == []


@pytest.mark.parametrize("code_ns", [NS, "code-other"], ids=["external_binding", "no_binding"])
async def test_a_stored_brief_is_served_over_an_external_binding_and_with_no_binding(
    wired: Any, builds: list[dict[str, Any]], code_ns: str
) -> None:
    """Every reader of such a code namespace reads its tracker alike, so the brief stored
    for all of them is the one point read's answer, with no build."""
    wired(_Source())
    repo = _Briefs()
    served = await _read(repo, ORG, code_ns)
    assert repo.reads == [(42, "m" * 40)] and builds == []
    assert served == brief._Served(repo.payload, "precomputed")


# The one build `_payload_for` asks for of the merged PR 42 when it reads no stored brief.
ONE_BUILD = [
    {"is_open": False, "pr_number": 42, "sha": "m" * 40, "store": True, "history_at_merge": False}
]


@pytest.mark.parametrize("code_ns", [NS, "code-other"], ids=["external_binding", "no_binding"])
async def test_a_process_with_no_read_of_the_tracker_links_reads_no_stored_brief(
    wired: Any, monkeypatch: pytest.MonkeyPatch, builds: list[dict[str, Any]], code_ns: str
) -> None:
    """Which tracker a code namespace is bound to is not known on a process that holds no
    read of the links: the store check answers Loom's store and asks no source, the stored
    brief stays unread and one build is asked for, and a pack leaves its tracker section
    out with no read."""
    src = wired(_Source())
    _links_unread(monkeypatch)
    degradations.begin()
    assert await packs.tracker_on_loom_store(ORG, code_ns)
    repo = _Briefs()
    served = await _read(repo, ORG, code_ns)
    assert repo.reads == [] and served == brief._Served(None, "missing")
    assert builds == ONE_BUILD
    assert degradations.current() == ["tracker: binding_overrides_unread (RuntimeError)"]
    assert await packs._tracker_lines(ORG, code_ns, 77, SYMS) == [] and src.naming_calls == []
    assert src.reads_loom_calls == 0


async def test_a_kept_read_of_the_tracker_links_decides_while_its_refresh_fails(
    wired: Any, monkeypatch: pytest.MonkeyPatch, builds: list[dict[str, Any]]
) -> None:
    """A read of the links the process holds decides past its interval while the refresh
    fails: the stored brief of an external binding is the one point read's answer, and
    the request carries the note of the failed refresh."""
    import time

    wired(_Source())
    _links_unread(monkeypatch)
    monkeypatch.setattr(binding, "_OVERRIDES_AT", time.monotonic() - 3600.0)
    degradations.begin()
    repo = _Briefs()
    served = await _read(repo, ORG, NS)
    assert repo.reads == [(42, "m" * 40)] and builds == []
    assert served == brief._Served(repo.payload, "precomputed")
    assert degradations.current() == ["tracker: binding_overrides_unread (RuntimeError)"]


async def test_a_process_with_an_unread_repository_registry_reads_no_stored_brief(
    wired: Any, monkeypatch: pytest.MonkeyPatch, builds: list[dict[str, Any]]
) -> None:
    """The operator's map binds through the repository registry, so while it is unread
    the store check answers Loom's store and asks no source: the stored brief stays unread
    and one build is asked for."""
    from server.code.domain.index import repos

    src = wired(_Source())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    degradations.begin()
    assert await packs.tracker_on_loom_store(ORG, NS)
    repo = _Briefs()
    served = await _read(repo, ORG, NS)
    assert repo.reads == [] and served == brief._Served(None, "missing")
    assert builds == ONE_BUILD and degradations.current() == []
    assert src.reads_loom_calls == 0


@pytest.mark.parametrize("request_of", REFUSED)
async def test_a_request_the_binding_refuses_gets_no_tracker_row_in_a_symbol_history_or_a_brief(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch, request_of: Any
) -> None:
    """The binding refuses the request before any row is read: a symbol history answers
    `tracker_unavailable` with no fact, link or open issue, and a brief's tracker section
    is `failed` with no row."""
    request_of(monkeypatch)

    async def bound(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        return tl.NAMESPACE

    monkeypatch.setattr(binding, "authorized_tracker_namespace", bound)
    with degradations.unit():
        side = await symbol_history._tracker_side(tl.ORG, CODE, [42], ["loadDataParts"])
        notes = degradations.current()
    assert side == ({}, [], [], tl.NAMESPACE, False)
    assert notes[-1] == "tracker: symbol_facts_unread (TrackerUnavailable)"
    with degradations.unit():
        tracker = await review_brief_build._tracker_section(_inputs(), SYMS, None)
        notes = degradations.current()
    assert tracker["status"] == rb.FAILED and not tracker.get("rows")
    assert notes[-1] == "code.review_brief: tracker_failed (TrackerUnavailable)"
    assert on_loom.statements == [] and on_loom.edge_calls == []
