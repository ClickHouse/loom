"""An instance transfer keeps a memory's label: an entry naming a namespace the plan lands
names that landing on the target, one naming a namespace the plan does not land keeps its
name and is held by no reader there, a row with an entry of an erased incarnation stays
behind, and a merge refuses a row it would store unlabelled.

A defect this fails on: an import that lands a labelled row under a source incarnation no
target reader holds, revives a row an erasure made unreadable, lands one under a name a
namespace of the target already serves or the plan lands, lands a key the target holds
under its other name, or merges a row and drops its label.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import instance_import as imp
from server.cli.instance_plan import NsDecision


def _head(key: str, **label: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "",
        "memory_key": key,
        "memory_type": "semantic",
        "value": '"v"',
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
        **label,
    }


ROWS = [
    _head("plain"),
    _head("mapped", input_namespaces=["ops#5"], reach_removed=["hr#2:everyone"]),
    _head("kept", input_namespaces=["vault#0", "user:alice@example.com"]),
    # `ops` was erased and made again since these rows were written: no reader held them.
    _head("stale", input_namespaces=["ops#4"]),
    _head("stale_removal", reach_removed=["ops#4:everyone"]),
    # A row of a namespace the plan skips lands nowhere: its label names nothing here.
    _head("skipped", namespace="vault", input_namespaces=["legacy#0"]),
]
# The export's `labels`: each namespace an entry names, at its incarnation when exported.
LABELS = [
    {"org": "acme", "namespace": "ops", "incarnation": 5, "named_by": ["team"]},
    {"org": "acme", "namespace": "hr", "incarnation": 2, "named_by": ["team"]},
    {"org": "acme", "namespace": "vault", "incarnation": 0, "named_by": ["team"]},
    {"org": "acme", "namespace": "legacy", "incarnation": 0, "named_by": ["vault"]},
]
OPS_TO = "ops-legacy"


def _run(*, held: set[str], ops_to: str = OPS_TO) -> Any:
    async def arecords(section: str) -> AsyncIterator[dict[str, Any]]:
        for r in {"memories": ROWS, "labels": LABELS}.get(section, []):
            yield dict(r)

    plan = SimpleNamespace(
        namespaces=[
            NsDecision("acme", "team", "acme", "team", "create"),
            NsDecision("acme", "ops", "acme", ops_to, "create"),
            NsDecision("acme", "hr", "acme", "people", "merge"),
            NsDecision("acme", "vault", "acme", "", "skip"),
        ],
        orgs={"acme": "acme"},
        problems=[],
    )
    counts: dict[str, int] = {}
    return SimpleNamespace(
        bundle=SimpleNamespace(arecords=arecords),
        plan=plan,
        targets={"acme": SimpleNamespace(namespaces={n: {} for n in held})},
        incarnations={},
        holders={},
        by_source={(d.source_org, d.source): d for d in plan.namespaces},
        counts=counts,
        count=lambda d, what, n=1: counts.__setitem__(what, counts.get(what, 0) + n),
        user_id=lambda o, u: u,
        subject=lambda o, s: s,
        person=lambda o, p: f"user:{p}",
    )


@pytest.fixture
def incarnations(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], int]]:
    from server.auth import namespace_labels
    from server.auth.namespace_labels import NamespaceLabelFacts

    bumped: list[tuple[str, list[str], int]] = []

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(incarnation=9 if n == "people" else 0) for n in names}

    async def bump(org: str, names: Any, incarnation: int) -> None:
        bumped.append((org, list(names), incarnation))

    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "bump_incarnation", bump)
    return bumped


async def test_a_landed_namespace_is_named_as_its_landing_at_the_targets_incarnation(
    incarnations: list[Any],
) -> None:
    run = _run(held=set())
    await imp._load_labels(run, bump=True)
    assert run.holders == {"acme": {"ops#5": "ops-legacy#0", "hr#2": "people#9"}}
    assert run.incarnations == {"acme": {"ops": 5, "hr": 2, "vault": 0}}
    d = run.plan.namespaces[0]
    mapped = imp._row(run, d, dict(ROWS[1]))
    assert mapped.input_namespaces == ["ops-legacy#0"]
    assert mapped.reach_removed == ["people#9:everyone"]
    kept = imp._row(run, d, dict(ROWS[2]))
    assert kept.input_namespaces == ["user:alice@example.com", "vault#0"]
    # The name no landing takes is given a fresh incarnation before any row lands.
    ((org, names, incarnation),) = incarnations
    assert (org, names) == ("acme", ["vault"]) and incarnation > 0
    assert run.plan.problems == []


async def test_a_row_labelled_with_an_erased_incarnation_stays_behind(
    incarnations: list[Any],
) -> None:
    """`ops` was erased and made again (incarnation 5) after rows were labelled `ops#4`: no
    reader of the source held them, so none lands as a row of the landed `ops`, readable by
    its readers there, and each is counted."""
    run = _run(held=set())
    await imp._load_labels(run, bump=True)
    stale = [dict(r) for r in ROWS if r["memory_key"].startswith("stale")]
    assert all(imp._stale(run, "acme", m) for m in stale)
    assert not any(imp._stale(run, "acme", dict(m)) for m in ROWS[:3])
    for m in stale:
        assert await imp._kept(run, m) is None
    assert run.counts == {"memories_of_erased_labels": 2}


async def test_a_name_the_plan_does_not_land_and_the_target_holds_is_a_problem(
    incarnations: list[Any],
) -> None:
    run = _run(held={"vault", "legacy"})
    await imp._load_labels(run, bump=False)
    assert run.plan.problems == [
        "acme: rows of the bundle are labelled with 'vault', and the target has or the plan "
        "lands a namespace 'vault': map 'vault' (rename or merge it), or skip the namespaces "
        "those rows belong to"
    ]
    assert incarnations == []  # the dry run writes nothing


async def test_a_name_the_plan_lands_another_namespace_as_is_a_problem(
    incarnations: list[Any],
) -> None:
    """The plan lands source `ops` as target `vault`, and rows are labelled with the source
    `vault` it does not land: a fresh incarnation for that name would leave every row
    labelled with the landed `ops` unreadable, so the plan names the clash."""
    run = _run(held=set(), ops_to="vault")
    await imp._load_labels(run, bump=False)
    assert [p.split(":")[1].strip() for p in run.plan.problems] == [
        "rows of the bundle are labelled with 'vault', and the target has or the plan lands a "
        "namespace 'vault'"
    ]


@pytest.mark.parametrize(
    ("ready", "carried", "refused"),
    [
        ({"label_writes_ready": False, "removals_ready": True}, (True, False), True),
        ({"label_writes_ready": True, "removals_ready": False}, (False, True), True),
        ({"label_writes_ready": False, "removals_ready": False}, (False, False), False),
        ({"label_writes_ready": True, "removals_ready": True}, (True, True), False),
    ],
)
async def test_a_labelled_import_is_refused_by_the_plan_until_the_rollout_is_done(
    monkeypatch: pytest.MonkeyPatch,
    ready: dict[str, bool],
    carried: tuple[bool, bool],
    refused: bool,
) -> None:
    """Refused before anything is written, never part way through the apply."""
    from server.auth import namespace_labels

    for name, answer in ready.items():

        async def gate(answer: bool = answer) -> bool:
            return answer

        monkeypatch.setattr(namespace_labels, name, gate)
    run = _run(held=set())
    await imp._label_problems(run, {"acme": carried})
    assert bool(run.plan.problems) is refused
    assert all("once its rollout is done" in p for p in run.plan.problems)


async def test_the_target_holds_a_key_under_its_name_or_its_shadow() -> None:
    """A row lands only where neither name holds its key: one current version per key."""
    asked: list[dict[str, Any]] = []

    class CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append(params)
            return [
                {
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                    "memory_key": "k",
                    "memory_type": "semantic",
                }
            ]

    held = await imp._held_keys(CH(), "acme", "team", keys=["k"])
    assert held == {("a", "-", "-", "k"): False}
    assert [p["names"] for p in asked] == [["team", "team~derived"]]


async def test_a_merge_refuses_a_row_that_carries_a_label_or_removals(
    incarnations: list[Any],
) -> None:
    run = _run(held=set())
    merge = NsDecision("acme", "team", "acme", "team", "merge")
    now = datetime(2026, 2, 1)
    for source in ROWS[1:3]:
        why = await imp._landing_problem(merge, imp._row(run, merge, dict(source)), now)
        assert why is not None and why.startswith("it carries a label or removals")


def _mapped_run(subjects: dict[str, str | None]) -> Any:
    """`_run` under a plan that maps each subject of `subjects` (None: dropped) and keeps
    every other one; a person entry finds its user as the import does."""
    run = _run(held=set())
    run.subject = lambda o, s: subjects.get(s, s)
    persons = imp._person_targets({("acme", s): to for s, to in subjects.items()})
    run.person = lambda o, p: persons.get((o, p.lower()), f"user:{p}")
    run.user_id = lambda o, u: (
        u
        if u == "-"
        else (subjects.get(f"user:{u}", f"user:{u}") or "").removeprefix("user:") or None
    )
    return run


@pytest.mark.parametrize("user", ["alice", "Alice"])
def test_a_person_entry_names_the_person_the_plan_maps_it_to(user: str) -> None:
    """A label names its person as the target knows them, so the person reads the row there
    and the source person's name grants nothing; a bot's form stays only where the plan maps
    the bot, else the plain entry the person's own reads hold. An entry holds its person in
    lower case, so it finds a source subject spelled in any case."""
    run = _mapped_run({f"user:{user}": "user:Alice-Src", "sa:helper": None, "sa:kept": "sa:kept-2"})
    d = run.plan.namespaces[0]
    cases = {
        ("user:alice",): ["user:alice-src"],
        ("user:alice/sa:helper",): ["user:alice-src"],
        ("user:alice/sa:kept", "ops#5"): ["ops-legacy#0", "user:alice-src/sa:kept-2"],
        # The `#0` an older build's write appends names the same person and bot.
        ("user:alice#0",): ["user:alice-src"],
        ("user:alice/sa:kept#0",): ["user:alice-src/sa:kept-2"],
    }
    run.holders = {"acme": {"ops#5": "ops-legacy#0"}}
    for entries, landed in cases.items():
        source = {**ROWS[0], "user_id": user, "input_namespaces": list(entries)}
        row = imp._row(run, d, source)
        assert row.user_id == "Alice-Src"
        assert sorted(row.input_namespaces) == landed


def test_a_person_the_plan_maps_apart_by_case_lands_for_no_one() -> None:
    """Two spellings of one person mapped to two target users: an entry, in lower case,
    cannot tell which, so its row lands for neither."""
    persons = imp._person_targets(
        {("acme", "user:Alice"): "user:a1", ("acme", "user:alice"): "user:a2"}
    )
    assert persons == {("acme", "alice"): None}
    same = imp._person_targets({("acme", "user:Bob"): "user:b", ("acme", "user:bob"): "user:b"})
    assert same == {("acme", "bob"): "user:b"}


async def test_a_row_whose_label_names_a_dropped_person_stays_behind() -> None:
    """A row labelled for a person the plan drops lands for no one: it stays behind and is
    counted, as a dropped user's own row is."""
    run = _mapped_run({"user:bob": None})
    d = run.plan.namespaces[0]
    for entry in ("user:bob", "user:bob/sa:helper", "user:bob#0"):
        source = {**ROWS[0], "input_namespaces": [entry]}
        assert imp._row(run, d, dict(source)) is None
        assert await imp._kept(run, dict(source)) is None
    assert run.counts == {"memories_of_dropped_users": 3}


class _Sink:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def __enter__(self) -> _Sink:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def write(self, row: dict[str, Any]) -> None:
        self.rows.append(row)


async def test_an_export_leaves_a_row_whose_label_carries_items_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bundle carries a label as its entries alone, so the target would serve a row whose
    label carries items by them: the export leaves it behind and counts it. It keeps only
    the rows whose label set it read as one that carries none, so a row whose set was
    stored after that read stays behind too."""
    from server.cli import instance_export as exp
    from server.core import pg

    sink = _Sink()
    heads = {
        "team": [{**_head("plain"), "label_set_id": 0}],
        "team~derived": [
            {**_head("labelled"), "label_set_id": 7, "input_namespaces": ["support"]},
            {**_head("items"), "label_set_id": 8},
            {**_head("items2"), "label_set_id": 8},
            {**_head("stored-since"), "label_set_id": 9},
        ],
    }
    asked: list[tuple[str, dict[str, Any]]] = []

    async def memory_heads(
        ch: Any, org: str, ns: str, *, history: bool
    ) -> AsyncIterator[dict[str, Any]]:
        assert not history
        for r in heads[ns]:
            yield r

    class _CH:
        async def query_all(
            self, sql: str, params: dict[str, Any], settings: dict[str, Any]
        ) -> list[dict[str, Any]]:
            asked.append((sql, params))
            return [{"label_set_id": 7}]

    monkeypatch.setattr(exp, "memory_heads", memory_heads)

    async def labels(w: Any, named: Any) -> None:
        assert named == {"acme": {"support": {"team"}}}

    monkeypatch.setattr(exp, "_labels", labels)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    writer = SimpleNamespace(section=lambda name: sink, with_memory_history=False)
    fenced = {"acme": {"team"}}
    _, _, left = await exp._memories(writer, _CH(), {"acme": ["team"]}, {}, fenced)  # type: ignore[arg-type]
    assert fenced == {"acme": {"team", "support"}}
    assert [r["memory_key"] for r in sink.rows] == ["plain", "labelled"]
    assert left == [{"kind": "memories_with_items", "org": "acme", "namespace": "team", "n": 3}]
    # Only the shadow's label sets are read, those that carry no items.
    ((sql, params),) = asked
    assert "item_set_id = 0" in sql and params == {"org": "acme", "ns": "team~derived"}
