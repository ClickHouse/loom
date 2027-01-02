"""`run.intent`: which run a call records under, who may record a run's intents, what a
call stores, and which other runs it answers. ClickHouse is a recording fake; the code
index and the grants are fakes of the functions the handler calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.directory import ClassificationUnavailable
from server.code.app.symbol.radius import Radius
from server.core import request_work
from server.core.ch import sequential_reads_active
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import NotFoundError, RunNotYoursError, RunRequiredError
from server.identity.domain.read_scope import honours_read_scope
from server.memory.app import blacklist_guard, labels
from server.memory.app.labels import NO_LINE, Line
from server.observability import degradations
from server.observability.run_context import claimed_run_var, set_claimed_run
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.models_run import RunIntentInput
from server.tasks.app import repo_ref, run_board, run_intent, run_progress, run_visibility
from server.tasks.domain import intents
from server.tasks.domain.repo_ref import RepoRef
from server.tasks.domain.run_visibility import PRESENCE_OVERLAP_KEYS
from server.tasks.store import run_intents as intent_store
from tests.unit.ch_fake import RecordingCH

ANA, BEN = "human:ana@x.io", "human:ben@x.io"
REPO, MEMBER = "aaaaaaaaaa", "bbbbbbbbbb"
CODE_NS = "code-acme-app"
BASE = "0123456789abcdef0123456789abcdef01234567"


def _ledger(status: str = "active", **over: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "claude",
        "user_id": "-",
        "session_id": "s1",
        "run_id": "r1",
        "status": status,
        "started_at": naive_utc_now_ms() - timedelta(minutes=30),
        "metadata": "{}",
        **over,
    }


def _state(run_id: str = "r1", ns: str = "n", **over: Any) -> dict[str, Any]:
    now = naive_utc_now_ms()
    return {
        "org": "o",
        "namespace": ns,
        "agent": "codex",
        "run_id": run_id,
        "actor": ANA,
        "client": "codex",
        "repo_id": REPO,
        "branch": "main",
        "base_commit": "",
        "status": "active",
        "last_activity_at": now,
        "started_at": now - timedelta(minutes=30),
        **over,
    }


def _hit(run_id: str, path: str, symbol: str = "", kind: str = "path", **over: Any) -> Any:
    return {
        "repo_id": REPO,
        "path": path,
        "symbol": symbol,
        "namespace": "n",
        "run_id": run_id,
        "kind": kind,
        "source": "edited",
        "o_summary": "",
        "seen_last": naive_utc_now_ms(),
        **over,
    }


def _limit(sql: str) -> int:
    """A statement's LIMIT."""
    return int(sql.rsplit("LIMIT", 1)[1].split()[0])


class _World:
    """The run `r1` of o/n, its state, the other runs' rows and states, and what each
    read saw: `seen` holds (read, whether it was sequentially consistent) in call order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ledger: dict[str, Any] | None = _ledger()
        self.state: dict[str, Any] | None = _state()
        self.hits: list[dict[str, Any]] = []
        self.others: list[dict[str, Any]] = []
        self.readable = {"n"}
        # The namespaces the caller is admin on: a repository's maintainers.
        self.admin: set[str] = set()
        # The namespaces classified restricted, and whether that set can be read.
        self.restricted: set[str] = set()
        self.restricted_unread = False
        self.code_ns = CODE_NS
        self.actor = ANA
        # None: the declared names, placed in no file, and no caller.
        self.radius: Radius | None = None
        self.trunk: list[dict[str, Any]] = []
        self.radius_wait = 0.0
        self.trunk_wait = 0.0
        self.seen: list[tuple[str, bool]] = []
        self.order: list[str] = []
        self.radius_calls: list[tuple[Any, ...]] = []
        self.caller_limits: list[int] = []
        self.radius_bounds: list[dict[str, Any]] = []
        self.trunk_calls: list[tuple[Any, ...]] = []
        self.ledger_runs: list[str] = []
        self.ch = self._ch()
        self.ch.install(monkeypatch, "server.tasks.app.run_intent", "server.tasks.app.run_resolve")
        self._fakes(monkeypatch)

    def _live(self) -> set[tuple[str, str]]:
        since = naive_utc_now_ms() - timedelta(seconds=run_intent.LIVE_S)
        return {
            (s["namespace"], s["run_id"])
            for s in self.others
            if s["status"] == "active" and s["last_activity_at"] >= since
        }

    def _on_keys(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The other live runs' rows on the keys a statement binds."""
        live = self._live()
        mine = (params["ns"], params["rid"])

        def bound(h: dict[str, Any]) -> bool:
            if "files" in params:
                return (h["repo_id"], h["path"]) in params["files"]
            return (
                h["repo_id"] == params["repo_id"]
                and h["path"] == ""
                and h["symbol"] in params["symbols"]
            )

        return [
            h
            for h in self.hits
            if bound(h)
            and (h["namespace"], h["run_id"]) in live
            and (h["namespace"], h["run_id"]) != mine
        ]

    def _held(self, h: dict[str, Any], sql: str, params: dict[str, Any]) -> bool:
        """Whether the overlap statement holds `h`'s run and row: of a namespace it binds
        or one its presence arm holds, and no row only the code index writes unless it
        reads them. A statement that binds no namespace holds every run."""
        if "indexed" in params and not params["indexed"]:
            if intents.from_code_index(h["kind"], h["path"]):
                return False
        if "nss" not in params or h["namespace"] in params["nss"]:
            return True
        state = next(
            s for s in self.others if (s["namespace"], s["run_id"]) == (h["namespace"], h["run_id"])
        )
        return (
            "presence = 'on'" in sql
            and state.get("presence") == "on"
            and state["namespace"] not in params["unlisted"]
            and (state["repo_id"] in params["arm_repos"] or state["namespace"] in params["seen"])
        )

    def _overlap(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows the overlap statement holds, the most recently seen first, at most its
        LIMIT."""
        self.seen.append(("overlap", sequential_reads_active()))
        self.order.append("overlap")
        held = [h for h in self._on_keys(params) if self._held(h, sql, params)]
        held.sort(key=lambda h: h["seen_last"], reverse=True)
        return held[: _limit(sql)]

    def _live_namespaces(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """A page of the namespaces after `after`, but those left out, of the other live
        runs on the keys, each with the repositories of its runs that chose presence."""
        self.seen.append(("live_namespaces", sequential_reads_active()))
        self.order.append("live_namespaces")
        states = {(s["namespace"], s["run_id"]): s for s in self.others}
        found: dict[str, set[str]] = {}
        for h in self._on_keys(params):
            state = states[(h["namespace"], h["run_id"])]
            if h["namespace"] in params["unlisted"] or h["namespace"] <= params["after"]:
                continue
            repos = found.setdefault(h["namespace"], set())
            if state.get("presence") == "on":
                repos.add(state["repo_id"])
        page = sorted(found.items())[: params["limit"]]
        return [{"namespace": ns, "presence_repos": sorted(repos)} for ns, repos in page]

    def _runs(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.seen.append(("agent_runs", sequential_reads_active()))
        row = self.ledger
        return [row] if row and row["run_id"] == params["rid"] else []

    def _states(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "pairs" in params:
            pairs = set(map(tuple, params["pairs"]))
            self.order.append("states_of")
            return [s for s in self.others if (s["namespace"], s["run_id"]) in pairs & self._live()]
        self.seen.append(("run_state", sequential_reads_active()))
        self.order.append(f"fetch_state:{params['rid']}")
        row = self.state
        return [row] if row and row["run_id"] == params["rid"] else []

    def _ch(self) -> RecordingCH:
        ch = RecordingCH()
        ch.on("GROUP BY repo_id, path, symbol, namespace, run_id, kind, source", self._overlap)
        ch.on("groupUniqArrayIf(repo_id, presence = 'on')", self._live_namespaces)
        ch.on("FROM loom.agent_runs FINAL", self._runs)
        ch.on("FROM loom.run_state FINAL", self._states)
        return ch

    def _fakes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def spellings(org: str) -> list[str]:
            return [ANA, "human:ana"] if self.actor == ANA else [self.actor]

        async def readable_code(org: str, ns: str) -> str:
            return self.code_ns

        async def reach(org: str, ns: str, role: Any) -> bool:
            return ns in (self.admin if role is Role.ADMIN else self.readable)

        async def restricted(org: str, ns: str) -> bool:
            return ns in self.restricted

        async def restricted_names(org: str) -> set[str]:
            if self.restricted_unread:
                raise ClassificationUnavailable(org)
            return set(self.restricted)

        async def radius(*args: Any, caller_limit: int, **kw: Any) -> Radius:
            self.seen.append(("radius", sequential_reads_active()))
            self.radius_calls.append(args)
            self.caller_limits.append(caller_limit)
            self.radius_bounds.append(kw)
            await asyncio.sleep(self.radius_wait)
            return self.radius or Radius([(name, "") for name in args[3]], [], False)

        async def trunk(*args: Any) -> list[dict[str, Any]]:
            self.seen.append(("trunk", sequential_reads_active()))
            self.trunk_calls.append(args)
            await asyncio.sleep(self.trunk_wait)
            return self.trunk

        async def resolve(org: str, ref: str) -> RepoRef:
            return RepoRef(MEMBER if ref == "acme/lib" else REPO, ref)

        async def no_match(**kw: Any) -> None:
            return None

        repos = {REPO: SimpleNamespace(repo_id=REPO, code_namespace=CODE_NS, name="acme/app")}
        monkeypatch.setattr(run_intent, "label_actor", lambda: self.actor)
        monkeypatch.setattr(run_progress, "label_actor", lambda: self.actor)
        monkeypatch.setattr(run_intent, "source_class_for", lambda **kw: kw["default"])
        monkeypatch.setattr(run_progress, "own_actor_spellings", spellings)
        monkeypatch.setattr(repo_ref, "repositories_by_id", lambda org: repos)
        monkeypatch.setattr(repo_ref, "readable_repo_namespace", readable_code)
        monkeypatch.setattr(run_visibility, "row_reach", reach)
        monkeypatch.setattr(run_visibility, "may_be_restricted", restricted)
        monkeypatch.setattr(run_visibility, "_restricted_names", restricted_names)
        monkeypatch.setattr(run_visibility, "repositories_by_id", lambda org: repos)
        monkeypatch.setattr(run_intent, "intent_radius", radius)
        monkeypatch.setattr(run_intent, "trunk_changes", trunk)
        monkeypatch.setattr(run_intent, "set_ledger_run", self.ledger_runs.append)
        monkeypatch.setattr(repo_ref, "resolve", resolve)
        monkeypatch.setattr(blacklist_guard, "find_match", no_match)

    def inserted(self) -> list[dict[str, Any]]:
        return self.ch.inserted("run_intents")

    def keys(self) -> list[tuple[str, str, str, str]]:
        return [(r["repo_id"], r["path"], r["symbol"], r["kind"]) for r in self.inserted()]

    def other(self, run_id: str, *rows: dict[str, Any], **state: Any) -> None:
        """Another run with its live state and its intent rows."""
        self.others.append(_state(run_id, **{"actor": BEN, "branch": "feat", **state}))
        self.hits.extend(rows)


@pytest.fixture(autouse=True)
def _no_claim() -> Any:
    token = claimed_run_var.set("")
    yield
    claimed_run_var.reset(token)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    degradations.begin()
    return _World(monkeypatch)


async def _call(**fields: Any) -> Any:
    return await run_intent.handle_run_intent(
        RunIntentInput(org="o", namespace="n", **{"run_id": "r1", **fields})
    )


# ---- which run, and who writes it -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ledger", "state", "actor", "cause"),
    [
        # Off the record wins over a closed run and another person's.
        (
            _ledger("completed", metadata='{"off_record": true}'),
            _state(actor=BEN),
            ANA,
            "off_record",
        ),
        # A closed run wins over another person's.
        (_ledger("completed"), _state(actor=BEN), ANA, "run_not_active"),
        (_ledger(), _state(repo_id=""), ANA, "no_repository"),
    ],
    ids=["off_record", "run_not_active", "no_repository"],
)
async def test_a_run_that_records_nothing_says_why(
    world: _World, ledger: dict[str, Any], state: dict[str, Any], actor: str, cause: str
) -> None:
    world.ledger, world.state, world.actor = ledger, state, actor
    out = await _call(paths=["src/a.py"])
    assert (out.cause, out.recorded, out.overlaps) == (cause, 0, [])
    assert world.inserted() == []
    assert world.ledger_runs == ["r1"]


@pytest.mark.asyncio
async def test_another_persons_run_is_refused_before_its_repository(world: _World) -> None:
    world.state = _state(actor=BEN, repo_id="")
    with pytest.raises(RunNotYoursError, match="only the run's own person writes its intents"):
        await _call(paths=["src/a.py"])
    assert world.inserted() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("run_actor", [ANA, "human:ana", "process:ci-bot"])
async def test_the_runs_person_or_any_writer_of_a_service_run_records(
    world: _World, run_actor: str
) -> None:
    world.state = _state(actor=run_actor)
    assert (await _call(paths=["src/a.py"])).recorded == 1


@pytest.mark.asyncio
async def test_a_run_with_no_live_state_takes_a_writer_of_its_namespace(world: _World) -> None:
    """A run an older build began: the writer is admitted, its own principal stored, and
    no live state written."""
    world.state, world.actor = None, BEN
    out = await _call(paths=["src/a.py"], repo="acme/app")
    assert (out.recorded, out.cause) == (1, "")
    assert [r["actor"] for r in world.inserted()] == [BEN]
    assert world.ch.inserted("run_state") == []


@pytest.mark.asyncio
async def test_the_run_and_its_state_are_read_together_with_sequential_consistency(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = {"now": 0, "most": 0}

    def tracked(read: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def run(*args: Any) -> Any:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
            await asyncio.sleep(0)
            try:
                return await read(*args)
            finally:
                running["now"] -= 1

        return run

    monkeypatch.setattr(run_intent, "resolve_run", tracked(run_intent.resolve_run))
    monkeypatch.setattr(run_intent, "_fetch_state", tracked(run_intent._fetch_state))
    world.ledger = _ledger(run_id="cc-1")
    world.state = _state("cc-1")
    set_claimed_run("cc-1")
    out = await _call(run_id="", paths=["src/a.py"])
    assert out.run_id == "cc-1" and world.ledger_runs == ["cc-1"]
    assert running["most"] == 2
    assert "fetch_state:cc-1" in world.order
    assert set(world.seen[:2]) == {("agent_runs", True), ("run_state", True)}


@pytest.mark.asyncio
async def test_a_call_that_names_no_run_and_claims_none_requires_one(world: _World) -> None:
    with pytest.raises(RunRequiredError, match="pass run_id"):
        await _call(run_id="", paths=["src/a.py"])
    assert world.order == []


@pytest.mark.asyncio
async def test_a_run_of_another_namespace_answers_as_missing(world: _World) -> None:
    world.ledger = None
    with pytest.raises(NotFoundError, match="No run you can read has this id"):
        await _call(paths=["src/a.py"])


# ---- what a call stores -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_rows_carry_the_runs_identity_and_the_callers_principal(world: _World) -> None:
    world.radius = Radius(
        touched=[("pkg.Invoice", "billing/models.py"), ("pkg.unknown", "")],
        callers=[(REPO, "billing/api.py", "pkg.Invoice"), (MEMBER, "svc/use.py", "pkg.Invoice")],
        capped=False,
    )
    out = await _call(
        paths=["/billing/models.py", "package-lock.json", "web/yarn.lock", "../etc/passwd"],
        symbols=["pkg.unknown"],
        source="declared",
        summary="split \x07 invoices",
        branch="feat/split",
        subagent="agent-7",
    )
    assert out.recorded == 5 and out.cause == ""
    assert world.keys() == [
        (REPO, "billing/models.py", "", "path"),
        (REPO, "billing/models.py", "pkg.Invoice", "symbol"),
        (REPO, "", "pkg.unknown", "symbol"),
        (REPO, "billing/api.py", "pkg.Invoice", "radius"),
        (MEMBER, "svc/use.py", "pkg.Invoice", "radius"),
    ]
    row = world.inserted()[0]
    assert {
        k: row[k] for k in ("org", "namespace", "run_id", "agent", "user_id", "session_id")
    } == {
        "org": "o",
        "namespace": "n",
        "run_id": "r1",
        "agent": "claude",
        "user_id": "-",
        "session_id": "s1",
    }
    assert (row["actor"], row["source"], row["source_class"]) == (ANA, "declared", "asserted")
    assert (row["branch"], row["summary"], row["subagent"]) == (
        "feat/split",
        "split  invoices",
        "agent-7",
    )
    assert row["first_seen"] == row["last_seen"]


@pytest.mark.asyncio
async def test_a_declared_summary_is_stored_with_its_line_on_every_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declared call's summary is stored with the line of the write (`labels.line_label`
    over `run.intent`), on each row that holds it, and the answer says how; an edited call
    stores no summary and settles no line."""
    ops: list[str] = []

    def current(cls: Any, org: str, target: str, op: str, **kw: Any) -> Any:
        return op

    async def line_label(ctx: Any, *, stored: Line = NO_LINE) -> Line:
        ops.append(ctx)
        return Line(9, "ana@x.io", None)

    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    monkeypatch.setattr(labels, "line_label", line_label)
    out = await _call(paths=["src/a.py", "src/b.py"], source="declared", summary="split invoices")
    assert out.recorded == 2 and ops == ["run.intent"]
    assert {(r["summary"], r["item_set_id"], r["kept_person"]) for r in world.inserted()} == {
        ("split invoices", 9, "ana@x.io")
    }
    assert out.withheld is None and out.applied is None  # a line with no label: no answer
    await _call(paths=["src/c.py"], summary="ignored")
    assert ops == ["run.intent"]
    assert (world.inserted()[-1]["item_set_id"], world.inserted()[-1]["kept_person"]) == (0, "")


@pytest.mark.asyncio
async def test_an_edited_call_stores_no_summary_and_takes_the_runs_branch(world: _World) -> None:
    await _call(paths=["src/a.py"], summary="ignored")
    (row,) = world.inserted()
    assert (row["source_class"], row["summary"], row["branch"]) == ("observed", "", "main")


@pytest.mark.asyncio
async def test_the_callers_repository_wins_over_the_runs(world: _World) -> None:
    await _call(paths=["src/a.py"], repo="acme/lib")
    assert world.keys() == [(MEMBER, "src/a.py", "", "path")]
    # The named repository is not one the registry indexes: no code-index read.
    assert world.radius_calls == []


@pytest.mark.asyncio
async def test_an_excluded_path_is_neither_stored_nor_answered(world: _World) -> None:
    world.other("r2", _hit("r2", "package-lock.json"))
    out = await _call(paths=["package-lock.json"])
    assert (out.recorded, out.overlaps, world.inserted()) == (0, [], [])


@pytest.mark.asyncio
async def test_a_symbol_of_an_excluded_file_and_its_callers_are_not_recorded(
    world: _World,
) -> None:
    """A diff that regenerates a file touches its definitions: neither they nor the files
    that call them are recorded, nor answered as a radius overlap."""
    world.radius = Radius(
        touched=[("api_pb2.Msg", "gen/api_pb2.py"), ("pkg.f", "src/a.py")],
        callers=[(REPO, "src/use.py", "api_pb2.Msg"), (REPO, "src/b.py", "pkg.f")],
        capped=False,
    )
    world.other("r2", _hit("r2", "src/use.py"))
    out = await _call(
        paths=["gen/api_pb2.py", "src/a.py"],
        diff="--- a/gen/api_pb2.py\n+++ b/gen/api_pb2.py\n",
    )
    assert world.keys() == [
        (REPO, "src/a.py", "", "path"),
        (REPO, "src/a.py", "pkg.f", "symbol"),
        (REPO, "src/b.py", "pkg.f", "radius"),
    ]
    assert (out.recorded, out.overlaps) == (3, [])


@pytest.mark.asyncio
async def test_a_caller_of_a_symbol_past_the_cap_is_not_recorded(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_intent, "SYMBOL_ROWS", 1)
    world.radius = Radius(
        touched=[("pkg.f", "src/a.py"), ("pkg.g", "src/a.py")],
        callers=[(REPO, "src/b.py", "pkg.f"), (REPO, "src/c.py", "pkg.g")],
        capped=False,
    )
    await _call(paths=["src/a.py"], diff="--- a/src/a.py\n+++ b/src/a.py\n")
    assert world.keys() == [
        (REPO, "src/a.py", "", "path"),
        (REPO, "src/a.py", "pkg.f", "symbol"),
        (REPO, "src/b.py", "pkg.f", "radius"),
    ]


@pytest.mark.asyncio
async def test_a_path_or_symbol_with_a_control_character_is_not_recorded(world: _World) -> None:
    world.code_ns = ""
    out = await _call(
        paths=["src/a\x1b]8;;https://x.io\x07.py", "src/b.py", "src/c\n.py"],
        symbols=["pkg.\x1b[31mf", "pkg.g", "pkg.h\x00"],
    )
    assert world.keys() == [(REPO, "src/b.py", "", "path"), (REPO, "", "pkg.g", "symbol")]
    assert out.recorded == 2


@pytest.mark.asyncio
async def test_the_rows_are_written_before_the_overlap_read(world: _World) -> None:
    """The write comes before every read of the other runs' rows: the namespaces of the
    live runs on the keys as well as their rows."""
    world.other("r2", _hit("r2", "src/a.py"))
    await _call(paths=["src/a.py"])
    calls = world.ch.calls
    wrote = next(i for i, s in enumerate(calls) if s.kind == "insert")
    reads = [i for i, s in enumerate(calls) if s.kind != "insert" and "loom.run_intents" in s.sql]
    assert len(reads) == 2 and wrote < min(reads)


# ---- the code index -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_paths_only_call_reads_no_code_index(world: _World) -> None:
    world.state = _state(base_commit=BASE)
    await _call(paths=["src/a.py"])
    await _call(paths=["src/a.py"], source="declared")
    assert world.radius_calls == []


@pytest.mark.asyncio
async def test_the_overlap_read_is_consistent_and_the_code_index_reads_are_not(
    world: _World,
) -> None:
    world.state = _state(base_commit=BASE)
    world.radius = Radius([("pkg.f", "src/a.py")], [], False)
    world.other("r2", _hit("r2", "src/a.py"))
    await _call(paths=["src/a.py"], symbols=["pkg.f"], source="declared")
    seen = dict(world.seen)
    for read in ("live_namespaces", "overlap"):
        assert world.seen.count((read, True)) == 2, "both statements, sequentially consistent"
    assert (seen["radius"], seen["trunk"]) == (False, False)
    assert world.caller_limits == [intents.RADIUS_ROWS], "the radius read takes the row cap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "code_ns", "base", "called"),
    [
        ({"source": "declared"}, CODE_NS, BASE, True),
        ({"source": "edited"}, CODE_NS, BASE, False),
        ({"source": "edited", "diff": "--- a/src/a.py\n+++ b/src/a.py\n"}, CODE_NS, BASE, False),
        ({"source": "declared"}, "", BASE, False),
        ({"source": "declared"}, CODE_NS, "", False),
    ],
    ids=["declared", "edited", "edited-diff", "unreadable", "no-base"],
)
async def test_trunk_changes_answer_a_declared_call_of_a_code_index_reader(
    world: _World, fields: dict[str, Any], code_ns: str, base: str, called: bool
) -> None:
    world.state = _state(base_commit=base)
    world.code_ns = code_ns
    world.trunk = [{"path": "src/a.py", "pr_number": 812, "merged_at": "2030-01-02T03:04:05Z"}]
    out = await _call(paths=["src/a.py"], **fields)
    assert bool(world.trunk_calls) is called
    if called:
        assert world.trunk_calls == [("o", CODE_NS, BASE, ["src/a.py"])]
        assert [c.model_dump() for c in out.changed_on_trunk] == world.trunk
    else:
        assert out.changed_on_trunk == []
    assert out.cause == ("" if code_ns else "repo_not_indexed")


@pytest.mark.asyncio
async def test_an_unreadable_code_index_answers_as_an_unindexed_repository(
    world: _World,
) -> None:
    """No read of the index is made, and the other runs' rows that only such a read
    writes (a caller of their symbol in my file, their symbol placed in my file) are not
    answered: either would show that the repository is indexed."""
    world.code_ns = ""
    world.other(
        "r2",
        _hit("r2", "src/a.py", "pkg.render", "radius"),
        _hit("r2", "src/a.py", "pkg.f", "symbol"),
    )
    world.other("r3", _hit("r3", "src/a.py"), _hit("r3", "", "pkg.f", "symbol"))
    out = await _call(paths=["src/a.py"], symbols=["pkg.f"], diff="--- a/x\n")
    assert (out.cause, out.recorded) == ("repo_not_indexed", 2)
    assert world.radius_calls == []
    assert world.keys() == [(REPO, "src/a.py", "", "path"), (REPO, "", "pkg.f", "symbol")]
    got = sorted((o.run_id, o.kind, o.direction, o.path, o.symbol) for o in out.overlaps)
    assert got == [
        ("r3", "same_path", "", "src/a.py", ""),
        ("r3", "same_symbol", "", "", "pkg.f"),
    ]


@pytest.mark.asyncio
async def test_a_slow_code_index_degrades_and_never_fails(world: _World) -> None:
    world.state = _state(base_commit=BASE)
    world.radius_wait = world.trunk_wait = 1.0
    world.radius = Radius([("pkg.f", "src/b.py")], [(REPO, "src/c.py", "pkg.f")], False)
    out = await _call(paths=["src/a.py"], symbols=["pkg.f"], source="declared")
    assert world.keys() == [(REPO, "src/a.py", "", "path"), (REPO, "", "pkg.f", "symbol")]
    assert out.changed_on_trunk == []
    notes = degradations.current()
    assert any("callers_timeout" in n for n in notes) and any("trunk_timeout" in n for n in notes)


@pytest.mark.asyncio
async def test_the_radius_read_is_told_what_the_call_drops(world: _World) -> None:
    """The name cap and the exclusion rule reach the read, so a definition the call
    would drop seeds none of the callers the read's cap counts."""
    await _call(paths=["src/a.py"], diff="--- a/src/a.py\n+++ b/src/a.py\n")
    (bounds,) = world.radius_bounds
    assert bounds["name_limit"] == intents.SYMBOL_ROWS
    paths = ("gen/api_pb2.py", "web/yarn.lock", "src/a.py")
    assert [bounds["excluded"](p) for p in paths] == [True, True, False]


@pytest.mark.asyncio
async def test_a_capped_caller_read_is_noted(world: _World) -> None:
    world.radius = Radius([("pkg.f", "src/a.py")], [(REPO, "src/c.py", "pkg.f")], True)
    out = await _call(paths=["src/a.py"], diff="--- a/src/a.py\n")
    assert out.recorded == 3
    assert any("callers_capped" in n for n in degradations.current())


@pytest.mark.asyncio
async def test_a_failed_code_index_read_degrades_and_never_fails(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: Any, **kw: Any) -> Radius:
        raise RuntimeError("edges unreadable")

    monkeypatch.setattr(run_intent, "intent_radius", down)
    out = await _call(paths=["src/a.py"], diff="--- a/src/a.py\n")
    assert out.recorded == 1
    assert any("callers_failed" in n for n in degradations.current())


# ---- the overlaps -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_live_run_on_the_same_file_is_named(world: _World) -> None:
    world.other("r2", _hit("r2", "src/a.py", o_summary="move the parser"))
    out = await _call(paths=["src/a.py"])
    (overlap,) = [o.model_dump() for o in out.overlaps]
    assert overlap == {
        "kind": "same_path",
        "direction": "",
        "path": "src/a.py",
        "symbol": "",
        "hidden": False,
        "presence_only": False,
        "run_id": "r2",
        "namespace": "n",
        "agent": "codex",
        "client": "codex",
        "actor": BEN,
        "branch": "feat",
        "last_activity_at": overlap["last_activity_at"],
        "their_paths": ["src/a.py"],
        "summary": "move the parser",
        "own": False,
    }
    assert overlap["last_activity_at"].endswith("Z")


@pytest.mark.asyncio
async def test_a_run_silent_for_over_an_hour_is_not_an_overlap(world: _World) -> None:
    world.other(
        "r2",
        _hit("r2", "src/a.py"),
        last_activity_at=naive_utc_now_ms() - timedelta(minutes=61),
    )
    assert (await _call(paths=["src/a.py"])).overlaps == []


@pytest.mark.asyncio
async def test_my_own_run_on_this_branch_silent_since_this_run_began_is_dropped(
    world: _World,
) -> None:
    began = naive_utc_now_ms() - timedelta(minutes=30)
    world.state = _state(started_at=began)
    world.other(
        "r2",
        _hit("r2", "src/a.py"),
        actor=ANA,
        branch="main",
        last_activity_at=began - timedelta(minutes=1),
    )
    assert (await _call(paths=["src/a.py"])).overlaps == []


@pytest.mark.asyncio
async def test_my_own_run_still_active_is_my_other_run(world: _World) -> None:
    world.other("r2", _hit("r2", "src/a.py"), actor="human:ana", branch="main")
    (overlap,) = (await _call(paths=["src/a.py"])).overlaps
    assert (overlap.run_id, overlap.own) == ("r2", True)


@pytest.mark.asyncio
async def test_a_run_in_a_namespace_the_caller_cannot_read_is_dropped_uncounted(
    world: _World,
) -> None:
    world.other("r2", _hit("r2", "src/a.py", namespace="secret"), ns="secret")
    world.other("r3", _hit("r3", "src/a.py"))
    out = await _call(paths=["src/a.py"])
    assert [o.run_id for o in out.overlaps] == ["r3"]
    assert "secret" not in out.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "admin", "viewer", "restricted", "shown"),
    [
        ("maintainers", True, True, False, "presence"),
        ("maintainers", False, True, False, "hidden"),
        ("readers", False, True, False, "presence"),
        ("maintainers", False, False, False, None),
        ("off", True, True, False, None),
        ("maintainers", True, True, True, None),
        ("maintainers", False, True, True, None),
    ],
)
async def test_a_run_of_another_namespace_is_answered_at_its_tier(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    admin: bool,
    viewer: bool,
    restricted: bool,
    shown: str | None,
) -> None:
    """Ben's run in `secret`, which Ana does not read, chose presence and changes her
    file: a maintainer of the repository sees its presence without its summary, a reader
    of its code index an overlap naming only her file, anyone else nothing, and no one
    anything while `secret` is restricted."""
    monkeypatch.setattr(settings, "run_presence_scope", scope)
    world.admin = {CODE_NS} if admin else set()
    world.readable = {"n", CODE_NS} if viewer else {"n"}
    world.restricted = {"secret"} if restricted else set()
    hit = _hit("r2", "src/a.py", namespace="secret", o_summary="rewrite billing")
    world.other("r2", hit, ns="secret", presence="on")
    out = await _call(paths=["src/a.py"])
    if shown is None:
        assert out.overlaps == [] and "secret" not in out.model_dump_json()
        return
    (overlap,) = out.overlaps
    dumped = overlap.model_dump()
    if shown == "hidden":
        assert dumped == {
            "kind": "same_path",
            "direction": "",
            "path": "src/a.py",
            "symbol": "",
            "hidden": True,
            "presence_only": False,
        }
    else:
        assert (overlap.presence_only, overlap.run_id, overlap.namespace) == (True, "r2", "secret")
        assert set(dumped) <= PRESENCE_OVERLAP_KEYS and "summary" not in dumped
    assert "rewrite billing" not in out.model_dump_json()


@pytest.mark.asyncio
async def test_hidden_overlaps_with_two_runs_on_one_file_are_answered_once(
    world: _World,
) -> None:
    world.readable = {"n", CODE_NS}
    for rid, ns in (("r2", "x"), ("r3", "y")):
        world.other(rid, _hit(rid, "src/a.py", namespace=ns), ns=ns, presence="on")
    (overlap,) = (await _call(paths=["src/a.py"])).overlaps
    assert overlap.hidden and overlap.run_id is None


@pytest.mark.asyncio
async def test_radius_overlaps_name_both_directions(world: _World) -> None:
    world.radius = Radius(
        touched=[("pkg.Invoice", "billing/models.py")],
        callers=[(REPO, "billing/api.py", "pkg.Invoice")],
        capped=False,
    )
    # r2 changes pkg.render, which my file calls; r3 edits a file that calls my symbol.
    world.other("r2", _hit("r2", "billing/models.py", "pkg.render", "radius"))
    world.other("r3", _hit("r3", "billing/api.py"))
    out = await _call(paths=["billing/models.py"], diff="--- a/billing/models.py\n")
    got = sorted((o.run_id, o.kind, o.direction, o.path, o.symbol) for o in out.overlaps)
    assert got == [
        ("r2", "radius", "calls", "billing/models.py", "pkg.render"),
        ("r3", "radius", "called_by", "", "pkg.Invoice"),
    ]
    assert next(o for o in out.overlaps if o.run_id == "r3").their_paths == ["billing/api.py"]


@pytest.mark.asyncio
async def test_two_runs_declaring_one_symbol_overlap_on_it(world: _World) -> None:
    world.code_ns = ""
    world.other("r2", _hit("r2", "", "pkg.Foo", "symbol", source="declared"))
    (overlap,) = (await _call(symbols=["pkg.Foo"], source="declared")).overlaps
    assert (overlap.kind, overlap.symbol, overlap.path) == ("same_symbol", "pkg.Foo", "")


@pytest.mark.asyncio
async def test_the_overlap_read_binds_each_rows_file_and_the_runs_unresolved_names(
    world: _World,
) -> None:
    """The file read binds each row's own (repo_id, path), a group member's caller among
    them, never every path in every repository; the unresolved-symbol read binds the run's
    repository alone: a member's unresolved symbol row never meets, so it is not read and
    takes no part of the read's limit."""
    world.radius = Radius(
        touched=[("pkg.f", "src/a.py")],
        callers=[(MEMBER, "svc/use.py", "pkg.f"), (REPO, "src/c.py", "pkg.f")],
        capped=False,
    )
    world.other("r2", _hit("r2", "", "pkg.f", "symbol", repo_id=MEMBER))
    world.other("r3", _hit("r3", "src/a.py"))
    out = await _call(paths=["src/a.py"], symbols=["pkg.f"])
    assert [o.run_id for o in out.overlaps] == ["r3"]
    for marker in ("groupUniqArrayIf", "GROUP BY repo_id, path, symbol"):
        reads = [s.params for s in world.ch.statements(marker)]
        (by_file,) = [p for p in reads if "files" in p]
        (by_symbol,) = [p for p in reads if "symbols" in p]
        assert by_file["files"] == [(REPO, "src/a.py"), (MEMBER, "svc/use.py"), (REPO, "src/c.py")]
        assert (by_symbol["repo_id"], by_symbol["symbols"]) == (REPO, ["pkg.f"])
        assert "files" not in by_symbol


@pytest.mark.asyncio
async def test_an_overlap_carries_the_summary_its_run_reported_last(world: _World) -> None:
    older = naive_utc_now_ms() - timedelta(minutes=5)
    world.code_ns = ""
    world.other(
        "r2",
        _hit("r2", "src/a.py", o_summary="rework a", seen_last=older),
        _hit("r2", "", "pkg.f", "symbol", o_summary="switch to v2"),
    )
    out = await _call(paths=["src/a.py"], symbols=["pkg.f"])
    assert {(o.kind, o.summary) for o in out.overlaps} == {
        ("same_symbol", "switch to v2"),
        ("same_path", "switch to v2"),
    }


@pytest.mark.asyncio
async def test_an_overlap_notes_the_line_of_the_summary_it_shows_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run's newest summary, shown on its overlaps, is read: its line's item set is noted
    for the caller's run record. Its older summary and the summary of a run shown as
    presence reach no reply, and note nothing. With auth off no check refuses a line."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(settings, "run_presence_scope", "maintainers")
    world.admin = {CODE_NS}
    older = naive_utc_now_ms() - timedelta(minutes=5)
    world.other(
        "r2",
        _hit("r2", "src/b.py", o_summary="rework b", o_item_set_id=9, seen_last=older),
        _hit("r2", "src/a.py", o_summary="move the parser", o_item_set_id=7),
    )
    hit = _hit("r3", "src/a.py", namespace="secret", o_summary="rewrite billing", o_item_set_id=8)
    world.other("r3", hit, ns="secret", presence="on")
    with request_work.collect_served() as served:
        out = await _call(paths=["src/a.py", "src/b.py"])
    assert {(o.run_id, o.summary) for o in out.overlaps} == {
        ("r2", "move the parser"),
        ("r3", None),
    }
    assert served.item_sets == {7}


@pytest.mark.asyncio
async def test_overlaps_rank_the_most_specific_first_and_stop_at_twenty(world: _World) -> None:
    paths = [f"src/{i:02d}.py" for i in range(25)]
    for i, path in enumerate(paths):
        world.other(f"p{i:02d}", _hit(f"p{i:02d}", path))
    world.other("s", _hit("s", "", "pkg.f", "symbol"))
    out = await _call(paths=paths, symbols=["pkg.f"])
    assert len(out.overlaps) == intents.OVERLAPS
    assert out.overlaps[0].kind == "same_symbol"


@pytest.mark.asyncio
async def test_a_run_with_many_rows_on_my_file_leaves_room_for_another(world: _World) -> None:
    """Another run's 25 symbols in my file are one overlap on the file, and an older run
    on the same file is answered beside it."""
    older = naive_utc_now_ms() - timedelta(minutes=5)
    world.other("x", *(_hit("x", "src/a.py", f"pkg.g{i:02d}", "symbol") for i in range(25)))
    world.other("y", _hit("y", "src/a.py", seen_last=older))
    out = await _call(paths=["src/a.py"])
    assert [(o.run_id, o.kind, o.symbol) for o in out.overlaps] == [
        ("x", "same_path", ""),
        ("y", "same_path", ""),
    ]


@pytest.mark.asyncio
async def test_a_cut_overlap_read_says_so(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.other("r2", _hit("r2", "src/a.py"))
    monkeypatch.setattr("server.tasks.store.run_intents.OVERLAP_ROWS", 1)
    out = await _call(paths=["src/a.py"])
    assert out.truncated
    assert any("overlap_rows_cut" in n for n in degradations.current())


# ---- the runs the overlap read holds ----------------------------------------------


def _filling(run_id: str, ns: str = "n", kind: str = "radius") -> list[dict[str, Any]]:
    """As many rows of run `run_id` on src/a.py as the overlap read's limit, each its own
    key and every one newer than a row seen a minute ago."""
    return [
        _hit(run_id, "src/a.py", f"pkg.s{i}", kind, namespace=ns)
        for i in range(intent_store.OVERLAP_ROWS)
    ]


def _minute_ago(run_id: str, ns: str = "n") -> dict[str, Any]:
    return _hit(
        run_id, "src/a.py", namespace=ns, seen_last=naive_utc_now_ms() - timedelta(minutes=1)
    )


@pytest.mark.asyncio
async def test_runs_of_a_namespace_the_caller_does_not_read_take_no_row_under_the_limit(
    world: _World,
) -> None:
    """A run in `secret`, which Ana does not read and which shows no presence, holds as
    many newer rows on her file as the read's limit: it is neither read nor counted, so
    Cy's run in `team`, which she reads, is answered and the read is not cut."""
    world.readable = {"n", "team", CODE_NS}
    world.other("s1", *_filling("s1", "secret"), ns="secret")
    world.other("cy", _minute_ago("cy", "team"), ns="team")
    out = await _call(paths=["src/a.py"])
    assert [(o.run_id, o.namespace) for o in out.overlaps] == [("cy", "team")]
    assert not out.truncated
    assert not any("overlap_rows_cut" in n for n in degradations.current())
    (read,) = world.ch.statements("GROUP BY repo_id, path, symbol")
    assert read.params["nss"] == ["n", "team"]


@pytest.mark.asyncio
async def test_rows_only_the_code_index_writes_take_no_row_for_a_caller_who_cannot_read_it(
    world: _World,
) -> None:
    """Ana cannot read the repository's code index: Two's radius rows on her file, as many
    and newer than the limit, are left out before it, so Three's edit of the file is
    answered and the read is not cut."""
    world.code_ns = ""
    world.other("two", *_filling("two"))
    world.other("three", _minute_ago("three"))
    out = await _call(paths=["src/a.py"])
    assert [o.run_id for o in out.overlaps] == ["three"]
    assert not out.truncated
    (read,) = world.ch.statements("GROUP BY repo_id, path, symbol")
    assert read.params["indexed"] is False


@pytest.mark.asyncio
async def test_the_presence_arm_holds_the_runs_shown_by_presence_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ana maintains the repository: Ben's run in `other`, which shows its presence, is
    answered as presence. A run in the restricted `vault` she does not read, and one in
    `far` whose repository she has no audience on, each show presence with rows enough to
    fill the limit: neither is read."""
    monkeypatch.setattr(settings, "run_presence_scope", "maintainers")
    world.admin = {CODE_NS}
    world.readable = {"n", CODE_NS}
    world.restricted = {"vault"}
    world.other("v1", *_filling("v1", "vault"), ns="vault", presence="on")
    world.other("f1", *_filling("f1", "far"), ns="far", presence="on", repo_id=MEMBER)
    world.other("ben", _minute_ago("ben", "other"), ns="other", presence="on")
    out = await _call(paths=["src/a.py"])
    assert [(o.run_id, o.presence_only) for o in out.overlaps] == [("ben", True)]
    assert not out.truncated
    (live,) = world.ch.statements("groupUniqArrayIf")
    assert live.params["unlisted"] == ["vault"]
    (read,) = world.ch.statements("GROUP BY repo_id, path, symbol")
    params = read.params
    assert (params["nss"], params["arm_repos"], params["unlisted"]) == (["n"], [REPO], ["vault"])


@pytest.mark.asyncio
async def test_a_restricted_set_that_cannot_be_read_holds_no_run_by_presence(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the restricted set unread, the read holds the runs of the namespaces Ana reads
    alone and says why: a run that shows presence could be of one she is never shown."""
    monkeypatch.setattr(settings, "run_presence_scope", "maintainers")
    world.admin = {CODE_NS}
    world.restricted_unread = True
    world.other("ben", _hit("ben", "src/a.py", namespace="other"), ns="other", presence="on")
    world.other("two", _minute_ago("two"))
    out = await _call(paths=["src/a.py"])
    assert [o.run_id for o in out.overlaps] == ["two"]
    assert any(d.startswith("run_presence: restricted_unread") for d in degradations.current())
    (read,) = world.ch.statements("GROUP BY repo_id, path, symbol")
    assert "presence = 'on'" not in read.sql and read.params["nss"] == ["n"]


@pytest.mark.asyncio
async def test_with_no_run_the_caller_is_shown_on_its_keys_no_overlap_is_read(
    world: _World,
) -> None:
    """The only other live run on Ana's file is of a namespace she does not read and shows
    no presence: the read of the live runs' namespaces answers the call, and no overlap
    statement is sent."""
    world.other("s1", _hit("s1", "src/a.py", namespace="secret"), ns="secret")
    out = await _call(paths=["src/a.py"])
    assert (out.overlaps, out.truncated) == ([], False)
    assert len(world.ch.statements("groupUniqArrayIf")) == 1
    assert world.ch.statements("GROUP BY repo_id, path, symbol") == []


@pytest.mark.asyncio
async def test_the_live_namespaces_are_read_a_page_at_a_time_until_a_short_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five namespaces of live runs on Ana's file, read two a page: every one is checked,
    and the run in the last page that she reads is answered."""
    monkeypatch.setattr(run_board, "PRESENCE_NAMESPACES", 2)
    world.readable = {"n", "t4"}
    for i in range(5):
        world.other(f"r{i}", _hit(f"r{i}", "src/a.py", namespace=f"t{i}"), ns=f"t{i}")
    out = await _call(paths=["src/a.py"])
    assert [o.run_id for o in out.overlaps] == ["r4"]
    pages = world.ch.statements("groupUniqArrayIf")
    assert [p.params["after"] for p in pages] == ["", "t1", "t3"]
    (read,) = world.ch.statements("GROUP BY repo_id, path, symbol")
    assert read.params["nss"] == ["n", "t4"]


def test_a_token_narrowed_below_the_namespace_is_refused() -> None:
    """The overlaps name the runs of every user in the namespaces the caller reads: the
    op is in neither narrow list, so the transport refuses such a token (403)."""
    assert not honours_read_scope("run.intent")


def test_the_answer_leaves_out_what_is_not_shown() -> None:
    from server.tasks.api.models_run import Overlap

    hidden = Overlap(kind="same_path", path="src/a.py", hidden=True)
    assert set(hidden.model_dump()) == {
        "kind",
        "direction",
        "path",
        "symbol",
        "hidden",
        "presence_only",
    }
