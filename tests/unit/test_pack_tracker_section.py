"""The PR pack's `qa` section: open issues naming the
touched functions and the PR's own QA line, read live from the tracker namespace
bound to the code namespace; absent when unbound, restricted (a code
namespace's cache must never hold a restricted tracker namespace's rows), or
unavailable. A binding on Loom's store answers each caller from its own reach: a pack
leaves its rows out, and a review brief serves them to its caller, is not stored and reads
no stored brief; the readers of the stored risk fit, of a stored pack's tracker section and
of the backport report read none over such a binding, and the status answers such a
namespace's state rows without the fit's. A pack writes each row of the section as one
line, as it does every line it joins, and a stored pack is cut of the section by position."""

from __future__ import annotations

import dataclasses
import json
import sys
from datetime import UTC, datetime
from typing import Any

import pytest

import server.code.app.backport_gaps as hg
import server.code.app.context as hc
import server.code.app.index.packs as packs
import server.identity.app.namespace_classification as ncls
import server.tracker.app.binding as binding
from server.code.api.models_context import CodeContextPackInput
from server.code.api.models_history import CodeBackportGapsInput
from server.code.app import review_brief as brief
from server.code.app import symbol_history
from server.code.app.index import review_brief as rb
from server.code.app.index import review_brief_build, risk_fit
from server.code.domain.index import risk_calibration as rc
from server.code.store import backport_gaps as gr
from server.code.store.index import CodeRepo
from server.core.errors import AuthInsufficientError
from server.core.field_classes import Declaration
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import backport as bp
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


# ---- the rows stored of a tracker for every reader of its code namespace alike


def _tracker_reads_are_off(mp: pytest.MonkeyPatch) -> None:
    mp.setattr(settings, "tracker_live_serve", False)


# The requests of a binding on Loom's store, and one with tracker reads switched off.
STORE_REQUESTS = [*REQUESTS, pytest.param(_tracker_reads_are_off, id="tracker_reads_are_off")]


class _State:
    """A code namespace's stored risk fit, which counts 40 merged changes of the author
    `u1`; `reads` keeps each state key read."""

    def __init__(self) -> None:
        self.fit: dict[str, Any] = {
            "coef": {name: 0.1 for name in rc.FEATURE_NAMES},
            "fit_at": "2026-09-10T00:00:00Z",
            "n": 400,
            "positives": 16,
            "base_rate": 0.04,
            "authors": {"u1": [40, 4]},
        }
        self.reads: list[str] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads.append(key)
        return json.dumps(self.fit)


async def _risk(org: str, ns: str, state: _State) -> dict[str, Any]:
    """The risk section a build of PR 42 by `u1` gets, a day after the stored fit."""
    inp = dataclasses.replace(_inputs(), org=org, ns=ns, author="u1")
    return await review_brief_build._risk_section(
        inp, [], state, now=lambda: datetime(2026, 9, 11, tzinfo=UTC)
    )


def _status_rows() -> dict[str, dict[str, str]]:
    """A code namespace's state rows as the status holds them: its head and its stored
    risk fit."""
    at = "2026-09-10 00:00:00"
    return {
        "git_head": {"value": "a" * 40, "detail": "", "updated_at": at},
        risk_fit.STATE_KEY: {
            "value": json.dumps(_State().fit),
            "detail": "n=400 positives=16 base_rate=0.04",
            "updated_at": at,
        },
    }


# The risk section of a namespace with no fit.
NO_FIT = rb.section(
    rb.EMPTY,
    verdict="no_fit",
    epistemic="prior",
    causes=["no_fit"],
    note="priors for ranking hypotheses, never a gate",
)

PACK_HEAD = [
    "# PR #42: a change title",
    "merge commit: mmmmmmmmmmmm · files changed: 1 · symbols touched: 0",
]
PACK_TESTS = ["", packs.SECTION_HEADERS["tests"], "- tests/test_x.py"]
PACK_TRACKER = ["", packs.SECTION_HEADERS["qa"], "- open #7 [critical]: an issue title"]
PACK_FILES = ["", packs.SECTION_HEADERS["files"], "- src/x.cpp"]
PACK = "\n".join([*PACK_HEAD, *PACK_TESTS, *PACK_TRACKER, *PACK_FILES])
# The pack with every section but the tracker's.
PACK_OTHER = "\n".join([*PACK_HEAD, *PACK_TESTS, *PACK_FILES])


class _Packs:
    """A code namespace's stored pack of PR 42, `PACK` unless one is given, whose tracker
    section holds an open issue's title; `reads` keeps each point read."""

    def __init__(self, pack: str = PACK) -> None:
        self.pack = pack
        self.reads: list[int] = []

    async def context_pack(self, org: str, ns: str, pr_number: int) -> dict[str, Any]:
        self.reads.append(pr_number)
        return {
            "pack": self.pack,
            "pack_tokens": packs.estimate_tokens(self.pack),
            "merge_commit_sha": "m" * 40,
        }


class _NoPack(_Packs):
    """A code namespace that holds no stored pack of PR 42; `reads` keeps each point read."""

    async def context_pack(self, org: str, ns: str, pr_number: int) -> Any:
        self.reads.append(pr_number)
        return None


async def _pack(
    mp: pytest.MonkeyPatch,
    org: str,
    ns: str,
    sections: list[str] | None = None,
    *,
    token_budget: int = 0,
    stored: _Packs | None = None,
) -> tuple[Any, _Packs]:
    """What `code.context_pack` answers for PR 42 of `ns`, and the pack repository it read."""
    stored = stored or _Packs()
    mp.setattr(hc, "schedule_code_trace", lambda **kw: None)
    mp.setattr(hc, "CodeRepo", lambda: stored)
    out = await hc.handle_code_context_pack(
        CodeContextPackInput(
            org=org,
            namespace=ns,
            pr_number=42,
            sections=sections or [],
            token_budget=token_budget,
        )
    )
    return out, stored


class _Report:
    """The backport report of a trunk: one row of release 26.6, for a fix only the tracker
    marks, under the tracker's title; `calls` keeps each read of the table."""

    def __init__(self, org: str, code_ns: str) -> None:
        self.row = gr.build_gap_row(
            org=org,
            code_namespace=code_ns,
            branch_namespace=f"{code_ns}-26-6",
            pr_number=42,
            branch="26.6",
            verdict="gap",
            wanted_source="tracker",
            pr_title="a change title",
        )
        self.calls: list[str] = []

    async def rows_for_branch(
        self, org: str, ns: str, branch_ns: str, **kw: Any
    ) -> list[dict[str, Any]]:
        self.calls.append("rows_for_branch")
        return [dict(self.row)]

    async def rows_for_namespace(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("rows_for_namespace")
        return [dict(self.row)]

    async def namespace_stats(self, org: str, ns: str, *, branches: list[str]) -> gr.GapStats:
        self.calls.append("namespace_stats")
        at = self.row["computed_at"]
        return gr.GapStats(
            fixes=1,
            rows=1,
            last_computed=at,
            first_computed=at,
            branch_last=dict.fromkeys(branches, at),
        )


@dataclasses.dataclass
class _Entry:
    """One configured entry of a repository: a code namespace and the branch it indexes."""

    org: str
    namespace: str
    git_branch: str
    repo: str = tl.REPO


@dataclasses.dataclass
class _ReportWorld:
    """`code.backport_gaps` over a trunk and its release branch 26.6, each readable: the
    report it reads, the branch namespaces each call authorized (a named branch) or asked
    the reach of (the expansion), and whether the authorization refuses."""

    report: _Report
    authorized: list[list[str]] = dataclasses.field(default_factory=list)
    refuses: bool = False


def _report_world(mp: pytest.MonkeyPatch, org: str, code_ns: str) -> _ReportWorld:
    import server.code.app.search_fanout as fanout
    from server.code.domain.index import repos

    world = _ReportWorld(_Report(org, code_ns))

    async def authorize(org: str, namespaces: list[str], *, op: str = "code.search") -> None:
        world.authorized.append(list(namespaces))
        if world.refuses:
            raise AuthInsufficientError("no")

    async def readable_subset(
        org: str, namespaces: list[str]
    ) -> tuple[list[str], list[dict[str, str]]]:
        world.authorized.append(list(namespaces))
        return list(namespaces), []

    entries = [_Entry(org, code_ns, "master"), _Entry(org, f"{code_ns}-26-6", "26.6")]
    mp.setattr(repos, "configured_repos", lambda: entries)
    mp.setattr(hg, "require_code_intel", lambda: None)
    mp.setattr(fanout, "authorize", authorize)
    mp.setattr(fanout, "readable_subset", readable_subset)
    mp.setattr(hg, "CodeBackportGapsRepo", lambda: world.report)
    return world


async def _gaps(org: str, ns: str, branch: str = "") -> Any:
    return await hg.handle_code_backport_gaps(
        CodeBackportGapsInput(org=org, namespace=ns, branch=branch)
    )


def _no_report_row(out: Any) -> bool:
    """Whether `out` is what `code.backport_gaps` answers when it reads no row of the
    report: no row, zero counts, empty stamps and `stale`."""
    none = {"fixes": 0, "rows": 0, "first_computed": "", "last_computed": ""}
    return (
        out.rows == []
        and out.fixes == 0
        and out.counts == {v: 0 for v in bp.VERDICTS}
        and out.counts_by_branch == {}
        and out.computed == none
        and out.stale is True
    )


@pytest.mark.parametrize("request_of", STORE_REQUESTS)
async def test_a_brief_s_risk_section_reads_no_fit_over_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch, request_of: Any
) -> None:
    """The weekly fit leaves such a namespace out, so a build sends no read of a stored fit:
    its risk section is the one a namespace with no fit gets, with no note of its own,
    whatever the request reads of the binding."""
    if request_of is not None:
        request_of(monkeypatch)
    state = _State()
    with degradations.unit():
        risk = await _risk(tl.ORG, CODE, state)
        notes = degradations.current()
    assert risk == NO_FIT and risk["status"] == rb.EMPTY
    assert risk["rows"] == [] and risk["rows_total"] == 0
    assert risk["note"] == review_brief_build.RISK_NOTE
    assert state.reads == [] and notes == []
    assert on_loom.statements == [] and on_loom.edge_calls == []


@pytest.mark.parametrize("request_of", STORE_REQUESTS)
async def test_the_status_s_state_rows_hold_no_risk_fit_over_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch, request_of: Any
) -> None:
    """`code.index_status` answers such a namespace's state rows without the fit's, in a
    map of its own, with no read of the binding and no note, whatever the request reads
    of the binding."""
    if request_of is not None:
        request_of(monkeypatch)
    rows = _status_rows()
    with degradations.unit():
        served = await risk_fit.state_rows_served(tl.ORG, CODE, rows)
        notes = degradations.current()
    assert served == {"git_head": rows["git_head"]}
    assert rows == _status_rows() and notes == []  # the map handed in holds the fit's row
    assert on_loom.statements == [] and on_loom.edge_calls == []


async def test_the_status_s_state_rows_hold_the_risk_fit_over_an_external_binding_and_with_no_binding(
    wired: Any,
) -> None:
    """Every reader of such a code namespace reads its tracker alike, so the status answers
    the map it holds, the fit's row in it. The source is asked for its store once for a
    bound namespace, no source is asked for a namespace with no binding, and a map with
    no fit row is answered as it is with no store check."""
    src = wired(_Source())
    rows = _status_rows()
    assert await risk_fit.state_rows_served(ORG, NS, rows) is rows
    assert src.reads_loom_calls == 1
    assert await risk_fit.state_rows_served(ORG, "code-other", rows) is rows
    assert src.reads_loom_calls == 1
    assert rows == _status_rows()
    src.on_loom = True  # the tracker `NS` is bound to reads Loom's store
    head_only = {"git_head": rows["git_head"]}
    assert await risk_fit.state_rows_served(ORG, NS, head_only) is head_only
    assert src.reads_loom_calls == 1


@pytest.mark.parametrize("request_of", STORE_REQUESTS)
@pytest.mark.parametrize(
    ("sections", "served"),
    [
        ([], PACK_OTHER),
        (["qa"], "\n".join(PACK_HEAD)),
        (["tests", "qa"], "\n".join([*PACK_HEAD, *PACK_TESTS])),
    ],
    ids=["every_section", "qa", "tests_and_qa"],
)
async def test_a_stored_pack_is_served_without_its_tracker_section_over_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate,
    monkeypatch: pytest.MonkeyPatch,
    request_of: Any,
    sections: list[str],
    served: str,
) -> None:
    """The binding answers each caller from its own reach, so `code.context_pack` serves a
    stored pack's header and its other sections, in pack order, and the request's
    `sections` filter applies to those: `qa` alone answers the header lines."""
    if request_of is not None:
        request_of(monkeypatch)
    out, stored = await _pack(monkeypatch, tl.ORG, CODE, sections)
    assert out.source == "precomputed" and out.merge_commit_sha == "m" * 40
    assert packs.SECTION_HEADERS["qa"] not in out.context
    assert "an issue title" not in out.context
    assert out.context == served
    assert out.tokens_used == packs.estimate_tokens(out.context) and not out.truncated
    assert stored.reads == [42]
    assert on_loom.statements == [] and on_loom.edge_calls == []


async def test_a_stored_pack_is_cut_before_the_budget_is_applied_over_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token budget applies to the pack as served: under a budget the stored pack does
    not fit and the pack without its tracker section does, `code.context_pack` answers
    that pack whole and not truncated. The case fails when the budget is applied before
    the tracker section is cut."""
    budget = packs.estimate_tokens(PACK_OTHER)
    assert budget < packs.estimate_tokens(PACK)
    out, stored = await _pack(monkeypatch, tl.ORG, CODE, token_budget=budget)
    assert out.context == PACK_OTHER and not out.truncated
    assert out.tokens_used == budget and out.source == "precomputed"
    assert stored.reads == [42]
    assert on_loom.statements == [] and on_loom.edge_calls == []


async def test_a_pull_request_with_no_stored_pack_is_answered_without_the_store_check(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store check runs only on a pack that was found: for a pull request with no
    stored pack `code.context_pack` answers `unavailable` after its one pack read. The
    case fails when the check is asked for a pull request with no stored pack."""
    asked: list[tuple[str, str]] = []

    async def check(org: str, ns: str) -> bool:
        asked.append((org, ns))
        return True

    monkeypatch.setattr(packs, "stored_tracker_rows_unread", check)
    out, stored = await _pack(monkeypatch, tl.ORG, CODE)
    assert out.context == PACK_OTHER and asked == [(tl.ORG, CODE)]  # asked for a pack found
    out, stored = await _pack(monkeypatch, tl.ORG, CODE, stored=_NoPack())
    assert out.source == "unavailable" and out.merge_commit_sha == "" and not out.truncated
    assert out.context.startswith(f"No precomputed context pack for PR #42 in {CODE}.")
    assert out.tokens_used == packs.estimate_tokens(out.context)
    assert stored.reads == [42] and asked == [(tl.ORG, CODE)]
    assert on_loom.statements == [] and on_loom.edge_calls == []


@pytest.mark.parametrize("request_of", STORE_REQUESTS)
@pytest.mark.parametrize("branch", ["", "26.6"], ids=["every_branch", "one_branch"])
async def test_the_backport_report_reads_no_row_over_a_binding_on_loom_s_store(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch, request_of: Any, branch: str
) -> None:
    """The nightly pass writes no row of such a trunk, so `code.backport_gaps` sends no
    statement of the report and answers no row, zero counts, empty stamps and `stale`,
    once every branch namespace is authorized."""
    if request_of is not None:
        request_of(monkeypatch)
    world = _report_world(monkeypatch, tl.ORG, CODE)
    out = await _gaps(tl.ORG, CODE, branch)
    assert world.report.calls == [] and _no_report_row(out)
    assert out.branches == [f"{CODE}-26-6"] and world.authorized == [[f"{CODE}-26-6"]]
    assert on_loom.statements == [] and on_loom.edge_calls == []


@pytest.mark.usefixtures("on_loom")
async def test_a_refused_branch_refuses_the_backport_report_with_no_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every branch namespace is authorized before the report is read: a refusal is the
    call's answer."""
    world = _report_world(monkeypatch, tl.ORG, CODE)
    world.refuses = True
    with pytest.raises(AuthInsufficientError):
        await _gaps(tl.ORG, CODE, "26.6")
    assert world.report.calls == [] and world.authorized == [[f"{CODE}-26-6"]]


async def test_a_store_check_that_fails_serves_no_stored_tracker_row(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store check that raises is answered as a binding on Loom's store, with a note:
    no fit, the pack without its tracker section, no report row, the status's state rows
    without the fit's; a brief built with the note is not stored."""

    async def unread(org: str, ns: str) -> bool:
        raise RuntimeError("the binding was not read")

    wired(_Source())
    monkeypatch.setattr(packs, "tracker_on_loom_store", unread)
    note = ["tracker: store_unread (RuntimeError)"]
    state = _State()
    with degradations.unit():
        risk = await _risk(ORG, NS, state)
        assert risk == NO_FIT and state.reads == [] and degradations.current() == note
        assert review_brief_build.mark_held_back({"sections": {"risk": risk}})
    with degradations.unit():
        out, stored = await _pack(monkeypatch, ORG, NS)
        assert out.context == PACK_OTHER and stored.reads == [42]
        assert out.source == "precomputed" and degradations.current() == note
    world = _report_world(monkeypatch, ORG, NS)
    with degradations.unit():
        out = await _gaps(ORG, NS)
        assert _no_report_row(out) and world.report.calls == []
        assert world.authorized == [[f"{NS}-26-6"]] and degradations.current() == note
    rows = _status_rows()
    with degradations.unit():
        served = await risk_fit.state_rows_served(ORG, NS, rows)
        assert served == {"git_head": rows["git_head"]} and degradations.current() == note


@pytest.mark.parametrize("code_ns", [NS, "code-other"], ids=["external_binding", "no_binding"])
async def test_a_process_with_no_read_of_the_tracker_links_reads_no_stored_tracker_row(
    wired: Any, monkeypatch: pytest.MonkeyPatch, code_ns: str
) -> None:
    """Which tracker a code namespace is bound to is not known on a process that holds no
    read of the links, so the readers answer as over a binding on Loom's store and ask no
    source: no fit, the pack without its tracker section, no report row, the status's state
    rows without the fit's."""
    src = wired(_Source())
    _links_unread(monkeypatch)
    state = _State()
    with degradations.unit():
        assert await _risk(ORG, code_ns, state) == NO_FIT and state.reads == []
    with degradations.unit():
        out, stored = await _pack(monkeypatch, ORG, code_ns)
        assert out.context == PACK_OTHER and stored.reads == [42]
    world = _report_world(monkeypatch, ORG, code_ns)
    with degradations.unit():
        assert _no_report_row(await _gaps(ORG, code_ns)) and world.report.calls == []
    rows = _status_rows()
    with degradations.unit():
        served = await risk_fit.state_rows_served(ORG, code_ns, rows)
        assert served == {"git_head": rows["git_head"]}
    assert src.reads_loom_calls == 0


async def test_a_stored_pack_is_served_without_its_tracker_section_while_the_registry_is_unread(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's map binds through the repository registry, so while it is unread the
    store check answers Loom's store and asks no source: `code.context_pack` for a named
    namespace serves the stored pack without its tracker section. The case fails when the
    pack is served whole or the source is asked for its store."""
    from server.code.domain.index import repos

    src = wired(_Source())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    out, stored = await _pack(monkeypatch, ORG, NS)
    assert out.context == PACK_OTHER and out.source == "precomputed"
    assert stored.reads == [42] and src.reads_loom_calls == 0


@pytest.mark.parametrize("code_ns", [NS, "code-other"], ids=["external_binding", "no_binding"])
async def test_stored_tracker_rows_are_read_over_an_external_binding_and_with_no_binding(
    wired: Any, monkeypatch: pytest.MonkeyPatch, code_ns: str
) -> None:
    """Every reader of such a code namespace reads its tracker alike: the stored fit scores
    the risk section, the stored pack is served whole and the report serves its rows."""
    src = wired(_Source())
    state = _State()
    with degradations.unit():
        risk = await _risk(ORG, code_ns, state)
        out, stored = await _pack(monkeypatch, ORG, code_ns)
        world = _report_world(monkeypatch, ORG, code_ns)
        every, one = await _gaps(ORG, code_ns), await _gaps(ORG, code_ns, "26.6")
        notes = degradations.current()
    assert risk["status"] == rb.SERVED and risk["verdict"] == "scored"
    assert risk["rows"][1]["author"] == "u1" and risk["rows"][1]["merged"] == 40
    assert state.reads == [risk_fit.STATE_KEY]
    assert out.context == PACK and out.source == "precomputed" and stored.reads == [42]
    for report in (every, one):
        assert [(r["pr_number"], r["title"]) for r in report.rows] == [(42, "a change title")]
        assert report.rows[0]["wanted_source"] == "tracker" and report.fixes == 1
        assert report.computed["rows"] == 1 and report.stale is False
    assert world.report.calls == [
        "rows_for_namespace",
        "namespace_stats",
        "rows_for_branch",
        "namespace_stats",
    ]
    assert notes == [] and src.naming_calls == []
    # the source is asked for its store once per build, per stored pack found and per report
    # call; no source is asked for a namespace with no binding
    assert src.reads_loom_calls == (1 + 1 + 2 if code_ns == NS else 0)


async def test_each_reader_asks_the_store_check_for_the_code_namespace_of_its_call(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `NS` bound to a tracker on Loom's store and `code-other` bound to none, the
    readers of `NS` read no row stored of its tracker (no fit, the pack without its tracker
    section, no report row, the status's state rows without the fit's) and the readers of
    `code-other` read theirs. The case fails when a reader asks the store check for another
    namespace than its call's."""
    src = wired(_Source())
    src.on_loom = True  # the tracker `NS` is bound to reads Loom's store
    state = _State()
    assert await _risk(ORG, NS, state) == NO_FIT and state.reads == []
    out, stored = await _pack(monkeypatch, ORG, NS)
    assert out.context == PACK_OTHER and stored.reads == [42]
    world = _report_world(monkeypatch, ORG, NS)
    assert _no_report_row(await _gaps(ORG, NS)) and world.report.calls == []
    rows = _status_rows()
    assert await risk_fit.state_rows_served(ORG, NS, rows) == {"git_head": rows["git_head"]}

    risk = await _risk(ORG, "code-other", state)
    assert risk["status"] == rb.SERVED and state.reads == [risk_fit.STATE_KEY]
    out, stored = await _pack(monkeypatch, ORG, "code-other")
    assert out.context == PACK and stored.reads == [42]
    world = _report_world(monkeypatch, ORG, "code-other")
    report = await _gaps(ORG, "code-other")
    assert [(r["pr_number"], r["title"]) for r in report.rows] == [(42, "a change title")]
    assert world.report.calls == ["rows_for_namespace", "namespace_stats"]
    assert await risk_fit.state_rows_served(ORG, "code-other", rows) is rows
    assert rows == _status_rows()


def test_a_pack_without_its_tracker_section_keeps_the_sections_the_build_names() -> None:
    """The header and every section under a header the build names but the tracker's, in
    pack order; a section under any other header is left out with it."""
    assert packs.without_tracker_section(PACK) == PACK_OTHER
    assert packs.without_tracker_section(PACK_OTHER) == PACK_OTHER
    other = "\n".join([*PACK_HEAD, "", "## Another header", "- a line", *PACK_FILES])
    assert packs.without_tracker_section(other) == "\n".join([*PACK_HEAD, *PACK_FILES])
    head_only = packs.filter_sections(packs.without_tracker_section(PACK), ["qa"])
    assert head_only == "\n".join(PACK_HEAD)


ROW_8 = "- open #8 [major]: another issue title"
HEAD_AND_TESTS = "\n".join([*PACK_HEAD, *PACK_TESTS])


def _stored(header: str, blank: bool) -> str:
    """`PACK` with a line equal to `header` and a second row inside its tracker section,
    after an empty line when `blank`."""
    inside = [*([""] if blank else []), header, ROW_8]
    return "\n".join([*PACK_HEAD, *PACK_TESTS, *PACK_TRACKER, *inside, *PACK_FILES])


# Every line boundary of `str.splitlines`, whitespace that is none of them, then a run of both.
SEPS = {
    "lf": "\n",
    "cr": "\r",
    "crlf": "\r\n",
    "vt": "\v",
    "ff": "\f",
    "fs": "\x1c",
    "gs": "\x1d",
    "rs": "\x1e",
    "nel": "\x85",
    "line_separator": "\u2028",
    "paragraph_separator": "\u2029",
    "tab": "\t",
    "two_spaces": "  ",
    "no_break_space": "\xa0",
    "mixed_run": " \n\n\t",
}


@pytest.mark.parametrize("sep", list(SEPS.values()), ids=list(SEPS))
async def test_a_pack_writes_each_row_of_its_tracker_section_as_one_line(
    wired: Any, sep: str
) -> None:
    """The section is its header and one line per row, each starting with `- `: every run
    of whitespace in a row's text, a line break of any kind included, is written as one
    space, with none at the row's end, in the fact line and in an issue's severity, its
    bisect outcome and its title alike. The `tests` filter of a pack built with those
    lines answers the head and the tests section."""
    tests_header = packs.SECTION_HEADERS["tests"]
    wired(
        _Source(
            issues=[
                {
                    "number": 7,
                    "title": "an issue title" + sep + tests_header,
                    "severity_level": "critical",
                },
                {"number": 8, "title": "another issue title", "severity_level": "major"},
                {"number": 9, "title": "", "severity_level": "minor"},
                {
                    "number": 10,
                    "title": "a change title" + sep,
                    "severity_level": "major" + sep + "impact",
                    "bisect_outcome": "CONVERGED" + sep + "early",
                },
            ],
            pr={
                "repo": REPO,
                "number": 77,
                "is_pr": 1,
                "has_test": 0,
                "ci_result": "success" + sep + tests_header,
                "reviewers": [],
                "labels": [],
            },
        )
    )
    lines = await packs._tracker_lines(ORG, NS, 77, SYMS)
    assert lines == [
        "",
        packs.SECTION_HEADERS["qa"],
        "- [tracker] #77: adds no test; CI success ## Related tests; fixes #12; backported by #90.",
        "- open #7 [critical]: an issue title ## Related tests",
        ROW_8,
        "- open #9 [minor]:",
        "- open #10 [major impact, bisect CONVERGED early]: a change title",
    ]
    assert all(row.splitlines() == [row] and row.startswith("- ") for row in lines[2:])
    pack = "\n".join([*PACK_HEAD, *PACK_TESTS, *lines, *PACK_FILES])
    assert packs.filter_sections(pack, ["tests"]) == HEAD_AND_TESTS


@pytest.mark.parametrize("blank", [False, True], ids=["no_empty_line", "empty_line"])
@pytest.mark.parametrize("name", [name for name in packs.SECTION_HEADERS if name != "qa"])
def test_a_stored_pack_is_cut_of_its_tracker_section_from_its_header_to_the_header_of_the_changed_files(
    name: str, blank: bool
) -> None:
    """Every line from the tracker header up to the last line that is the header of the
    changed files is left out, whatever it holds: the pack's other sections are answered."""
    stored = _stored(packs.SECTION_HEADERS[name], blank)
    assert packs.without_tracker_section(stored) == PACK_OTHER


def test_the_cut_of_the_tracker_section_by_position() -> None:
    """The cut starts at the first line that is the tracker header and ends before the last
    line that is the header of the changed files, or at the pack's end with no such line
    after the tracker header; a header is its text with any whitespace after it."""
    cut, headers = packs.without_tracker_section, packs.SECTION_HEADERS
    qa, tests, files = headers["qa"], headers["tests"], headers["files"]
    head_and_files = "\n".join([*PACK_HEAD, *PACK_FILES])
    # the tracker section last, with and without a line equal to a named header inside it
    assert cut("\n".join([*PACK_HEAD, *PACK_TESTS, *PACK_TRACKER])) == HEAD_AND_TESTS
    last = [*PACK_HEAD, *PACK_TESTS, *PACK_TRACKER, tests, ROW_8]
    assert cut("\n".join(last)) == HEAD_AND_TESTS
    # the only header of the changed files before the tracker header: cut to the end
    assert cut("\n".join([*PACK_HEAD, *PACK_FILES, *PACK_TRACKER, ROW_8])) == head_and_files
    # each of the two headers followed by spaces
    spaced_files = ["", files + " ", "- src/x.cpp"]
    spaced = [*PACK_HEAD, *PACK_TESTS, "", qa + "  ", tests, ROW_8, *spaced_files]
    assert cut("\n".join(spaced)) == "\n".join([*PACK_HEAD, *PACK_TESTS, *spaced_files])
    # two tracker headers: from the first
    twice = [*PACK_HEAD, *PACK_TESTS, *PACK_TRACKER, tests, ROW_8, *PACK_TRACKER, *PACK_FILES]
    assert cut("\n".join(twice)) == PACK_OTHER
    # two headers of the changed files after the tracker header: to the last
    assert cut(_stored(files, False)) == PACK_OTHER
    # no tracker header
    assert cut("\n".join(PACK_HEAD)) == "\n".join(PACK_HEAD) and cut("") == ""
    # a pack whose rows are one line each and that holds each of the two headers once
    assert cut(PACK) == packs.filter_sections(PACK, [name for name in headers if name != "qa"])


async def test_a_stored_pack_is_cut_by_position_before_the_sections_filter_and_the_budget(
    on_loom: tl.LoomGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a binding on Loom's store `code.context_pack` cuts the stored pack of its
    tracker section by position, then applies the request's `sections` and the token
    budget to the pack as cut: `tokens_used` and `truncated` are of the context served."""
    stored_pack = _stored(packs.SECTION_HEADERS["tests"], False)
    for sections, served in (
        ([], PACK_OTHER),
        (["tests"], HEAD_AND_TESTS),
        (["tests", "qa"], HEAD_AND_TESTS),
        (["qa"], "\n".join(PACK_HEAD)),
    ):
        out, stored = await _pack(monkeypatch, tl.ORG, CODE, sections, stored=_Packs(stored_pack))
        assert out.context == served and out.source == "precomputed" and not out.truncated
        assert out.tokens_used == packs.estimate_tokens(out.context) and stored.reads == [42]
    budget = packs.estimate_tokens(PACK_OTHER)
    out, stored = await _pack(
        monkeypatch, tl.ORG, CODE, token_budget=budget, stored=_Packs(stored_pack)
    )
    assert out.context == PACK_OTHER and not out.truncated and out.tokens_used == budget
    assert stored.reads == [42]
    # a budget over the head and the tests section and under the pack as cut
    tight = packs.estimate_tokens(HEAD_AND_TESTS) + 3
    assert tight == 34 and tight < budget
    out, stored = await _pack(
        monkeypatch, tl.ORG, CODE, token_budget=tight, stored=_Packs(stored_pack)
    )
    assert out.context == packs.fit_pack_budget(PACK_OTHER, tight)[0] and out.truncated
    assert "issue title" not in out.context
    assert out.tokens_used == packs.estimate_tokens(out.context) and stored.reads == [42]
    assert on_loom.statements == [] and on_loom.edge_calls == []


# The twelve texts of a pack that the build reads, each with its value in the base pack.
TEXTS = {
    "title": "a change title (#7)",
    "symbol_name": "pkg::f",
    "signature": "(a, b)",
    "symbol_path": "src/s.cpp",
    "caller_name": "pkg::g",
    "caller_path": "src/k.cpp",
    "co_change_path": "src/g.cpp",
    "test_path": "tests/test_t.py",
    "review_path": "src/r.cpp",
    "review_author": "ci",
    "related_title": "another change title",
    "changed_path": "src/c.cpp",
}
# Each entry of `SEPS` as a pack holds it inside a title, a name or a path: the escape of
# each line boundary, any other whitespace as it is.
WRITTEN = {
    "lf": "\\n",
    "cr": "\\r",
    "crlf": "\\r\\n",
    "vt": "\\x0b",
    "ff": "\\x0c",
    "fs": "\\x1c",
    "gs": "\\x1d",
    "rs": "\\x1e",
    "nel": "\\x85",
    "line_separator": "\\u2028",
    "paragraph_separator": "\\u2029",
    "tab": "\t",
    "two_spaces": "  ",
    "no_break_space": "\xa0",
    "mixed_run": " \\n\\n\t",
}


def _forms(name: str, sep: str) -> list[tuple[str, str]]:
    """Text `name` as (handed to the build, written in the pack) in five forms, with
    separator `sep` before the text of the tracker header, before that of the header of the
    changed files, inside the text, at its start and at its end (a title is written without
    the whitespace at its end); a signature holds it in place of its one space, at both
    ends and at its end alone."""
    base, handed, written = TEXTS[name], SEPS[sep], WRITTEN[sep]
    qa, files = packs.SECTION_HEADERS["qa"], packs.SECTION_HEADERS["files"]
    if name == "signature":
        return [
            (base + handed + qa, f"{base} {qa}"),
            (base + handed + files, f"{base} {files}"),
            ("(a," + handed + "b)", base),
            (handed + base + handed, base),
            (base + handed, base),
        ]
    return [
        (base + handed + qa, base + written + qa),
        (base + handed + files, base + written + files),
        (base[:1] + handed + base[1:], base[:1] + written + base[1:]),
        (handed + base, written + base),
        (base + handed, base if name == "title" else base + written),
    ]


def _sections_of(texts: dict[str, str]) -> dict[str, list[str]]:
    """The lines of the pack of PR 7 that holds `texts`: its head under "" and the rows of
    each section under the section's name."""
    return {
        "": [
            f"# PR #7: {texts['title']}",
            "merge commit: cccccccccccc · files changed: 2 · symbols touched: 1",
        ],
        "symbols": [
            "callers below are lower_bound (treesitter_only_files)",
            f"- `{texts['symbol_name']}{texts['signature']}` — {texts['symbol_path']}:42"
            " · 1 caller",
            f"    ← `{texts['caller_name']}` ({texts['caller_path']}:9)",
        ],
        "co_change": [
            f"- {texts['co_change_path']} (changed in 4 of the last 4 PRs touching these files)"
        ],
        "tests": [f"- {texts['test_path']}"],
        "reviews": [
            f'- {texts["review_path"]}:12 — "a review comment" (#5, @{texts["review_author"]})'
        ],
        "prs": [f"- #5: {texts['related_title']} (1 shared files)"],
        "qa": PACK_TRACKER[2:],
        "files": [f"- {texts['changed_path']}", "- src/w.cpp"],
    }


def _joined(sections: dict[str, list[str]], names: list[str]) -> str:
    """The head of `sections` and its sections `names`, each after an empty line and under
    its header, as one text."""
    lines = list(sections[""])
    for name in names:
        lines += ["", packs.SECTION_HEADERS[name], *sections[name]]
    return "\n".join(lines)


async def _built(
    mp: pytest.MonkeyPatch, texts: dict[str, str], *, commit_sha: str = "c" * 40
) -> str:
    """The pack the build writes for PR 7 and the sha `commit_sha` over a repository whose
    reads answer from `texts`, one row each and four pull requests for the co-change row,
    and a tracker that answers the row of `PACK_TRACKER`."""

    class _NoRows:
        async def query_all(self, *_a: Any, **_k: Any) -> list[Any]:
            return []

    async def tracker_lines(*_a: Any) -> list[str]:
        return list(PACK_TRACKER)

    async def live_callers_of_symbols(org: str, ns: str, ids: list[str], *, limit: int) -> Any:
        assert ids == ["s1"]
        return [
            {
                "f": texts["caller_name"],
                "t": texts["symbol_name"],
                "path": texts["caller_path"],
                "line": 9,
            }
        ]

    async def pr_history_for(org: str, ns: str, *, paths: list[str], limit: int) -> Any:
        return [
            {"pr_number": n, "files": ["src/w.cpp", texts["co_change_path"]]} for n in (1, 2, 3, 4)
        ]

    async def related_tests_for_paths(org: str, ns: str, paths: list[str]) -> list[str]:
        return [texts["test_path"]]

    async def review_comments_for(
        org: str, ns: str, paths: list[str], *, exclude_pr: int, limit: int
    ) -> Any:
        return [
            {
                "pr_number": 5,
                "path": texts["review_path"],
                "line": 12,
                "author": texts["review_author"],
                "body": "a review comment",
            }
        ]

    async def prs_overlapping_paths(org: str, ns: str, paths: list[str], *, exclude_pr: int) -> Any:
        return [{"pr_number": 5, "title": texts["related_title"], "overlap": 1}]

    mp.setattr(packs, "_tracker_lines", tracker_lines)
    repo: Any = CodeRepo(_NoRows())  # type: ignore[arg-type]
    repo.live_callers_of_symbols = live_callers_of_symbols
    repo.pr_history_for = pr_history_for
    repo.related_tests_for_paths = related_tests_for_paths
    repo.review_comments_for = review_comments_for
    repo.prs_overlapping_paths = prs_overlapping_paths
    return await packs.build_pr_pack(
        repo,
        "org-a",
        "a",
        pr_number=7,
        title=texts["title"],
        commit_sha=commit_sha,
        changed_paths=[texts["changed_path"], "src/w.cpp"],
        changed_symbols=[
            {
                "symbol_id": "s1",
                "qualified_name": texts["symbol_name"],
                "signature": texts["signature"],
                "path": texts["symbol_path"],
                "start_line": 42,
            }
        ],
    )


@pytest.mark.parametrize("sep", list(SEPS))
@pytest.mark.parametrize("text", [*TEXTS, "every_text"])
async def test_a_pack_writes_each_text_on_the_line_the_build_joins_it_on(
    monkeypatch: pytest.MonkeyPatch, text: str, sep: str
) -> None:
    """Each title, name, signature and path the build reads is on the line the build joins
    it on, one text at a time and all twelve at once, in each form of `_forms`: a signature
    holds every run of the separators of `SEPS` as one space, with none at its ends, and
    any other text holds the escape of each line boundary, with a tab, two spaces and a
    no-break space as they are, except at the end of a title, which is written without
    them. The lines of the pack are the elements the build wrote, the lines that start with
    `## ` are the build's headers in order, the pack without its tracker section is the
    pack without those three lines, and the filter of each section answers the head and
    that section."""
    names = list(packs.SECTION_HEADERS)
    for form in range(5):
        handed, written = dict(TEXTS), dict(TEXTS)
        for name in TEXTS if text == "every_text" else [text]:
            handed[name], written[name] = _forms(name, sep)[form]
        pack = await _built(monkeypatch, handed)
        sections = _sections_of(written)
        assert pack == _joined(sections, names)
        assert pack.splitlines() == pack.split("\n")
        headers = [line for line in pack.split("\n") if line.startswith("## ")]
        assert headers == list(packs.SECTION_HEADERS.values())
        other = _joined(sections, [name for name in names if name != "qa"])
        assert packs.without_tracker_section(pack) == other
        for name in names:
            assert packs.filter_sections(pack, [name]) == _joined(sections, [name])


@pytest.mark.parametrize("sep", list(SEPS))
async def test_a_pack_writes_a_text_outside_the_twelve_on_its_line(
    monkeypatch: pytest.MonkeyPatch, sep: str
) -> None:
    """A separator inside the sha the build is handed is on the head's second line as a
    title, a name or a path holds it: the escape applies where the build joins its
    elements."""
    handed, written = SEPS[sep], WRITTEN[sep]
    pack = await _built(monkeypatch, TEXTS, commit_sha="ccccc" + handed + "c" * 34)
    sections = _sections_of(TEXTS)
    sha = "ccccc" + written + "c" * (7 - len(handed))
    sections[""][1] = f"merge commit: {sha} · files changed: 2 · symbols touched: 1"
    assert pack == _joined(sections, list(packs.SECTION_HEADERS))
    assert pack.splitlines() == pack.split("\n")


async def test_a_pack_leaves_out_a_placeholder_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """A signature that starts with `(scip:` is left out of its symbol's row."""
    pack = await _built(monkeypatch, {**TEXTS, "signature": "(scip:deadbeef)"})
    sections = _sections_of({**TEXTS, "signature": ""})
    assert pack == _joined(sections, list(packs.SECTION_HEADERS))
    assert "- `pkg::f` — src/s.cpp:42 · 1 caller" in pack.split("\n")


def test_the_line_ends_a_pack_escapes_are_the_ones_splitlines_ends_a_line_at() -> None:
    """`_LINE_ENDS` holds exactly the characters `str.splitlines` ends a line at."""
    ends = {c for c in range(sys.maxunicode + 1) if len(f"a{chr(c)}b".splitlines()) == 2}
    assert set(packs._LINE_ENDS) == ends


async def test_a_signature_holds_every_whitespace_character_as_one_space(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run of every character `str.isspace` names is one space of a signature, and none
    at its ends."""
    run = "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace())
    pack = await _built(monkeypatch, {**TEXTS, "signature": f"{run}(a,{run}b){run}"})
    assert pack == _joined(_sections_of(TEXTS), list(packs.SECTION_HEADERS))


async def test_a_budget_keeps_a_row_of_a_pack_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """A parameter list on several lines is one row of the pack, with single spaces, and at
    every budget from the pack's size down to 1 each line `fit_pack_budget` answers that
    starts with `- ` or four spaces is a row of the pack."""
    pack = await _built(monkeypatch, {**TEXTS, "signature": "(\n    a,\n    b,\n)"})
    sections = _sections_of({**TEXTS, "signature": "( a, b, )"})
    assert pack == _joined(sections, list(packs.SECTION_HEADERS))
    row = "- `pkg::f( a, b, )` — src/s.cpp:42 · 1 caller"
    rows = [line for name in packs.SECTION_HEADERS for line in sections[name]]
    assert row in rows
    size = packs.estimate_tokens(pack)
    assert size == 198 and packs.fit_pack_budget(pack, size) == (pack, False)
    kept_rows = set()
    for budget in range(size - 1, 0, -1):
        fitted, truncated = packs.fit_pack_budget(pack, budget)
        assert truncated and packs.estimate_tokens(fitted) <= budget
        kept = [line for line in fitted.split("\n") if line.startswith(("- ", "    "))]
        assert set(kept) <= set(rows)
        kept_rows.add(tuple(line for line in kept if line.startswith("- `pkg::f")))
    assert kept_rows == {(row,), ()}
