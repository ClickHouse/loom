"""`entity.decide` and `entity.history` on entity addresses, over pairs, records, aliases
and mention links held in memory: every refusal before any read or write; the fleet and
link gates on a dry run and a commit alike; a dry run that lists the readable mentions
it resolves again, now and with the decision, named as the links read names them, counts
them up to one past its list and says its read was cut, each over the links the caller
may read alone, reading on past one it may not, and writes nothing; a commit that writes
the audit row, the identity key, the decision row, the alias and the suggestion row in
that order, each fatal, whose retry
writes the same decision and counts the suggestion it settles once; a repeat that writes
no audit row or decision row; another decision in force that blocks; a revoke that
tombstones the alias and opens the suggestion again, whose retry after its row landed
finishes and counts it, a decision made again after it that is the next one, and a stale
revoke that leaves the suggestion another decision settled; a record of another
namespace the caller holds, read as no record; a `same` on two records that joins those
two only, never through a third, and only while the record read serves the partner, and
a `different` that keeps apart two records a verified key joins; and the history of an
address, newest first, with the suggestions naming it shown on the first page to a
namespace admin only, left out, named in `degraded` and marked the server's when the admin
check cannot be read, and a later page that asks no admin check."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.fail_closed import answered_unverified, note_answered_unverified
from server.core import namespace_write_marks, request_work
from server.core.datetimes import as_aware_utc
from server.core.diagnostics import codes_only
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.app import entity_link_reads, item_links_read, item_links_write
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import AliasReason
from server.knowledge.store import item_links as link_store
from server.memory.api.models_entity import EntityDecideInput, EntityHistoryInput
from server.memory.app import entity_address_decide, entity_decide, entity_history, entity_read
from server.memory.app import identity as identity_app
from server.memory.domain.entity_identity import decision_id
from server.memory.domain.entity_kinds import pair_ends
from server.memory.domain.entity_suggest import PairRow
from server.memory.store import entity_pairs
from server.observability import audit, degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS
from tests.unit.principals import acting_as, principal
from tests.unit.test_entity_read import SERVICE, T0, World, _mk, _record

ORG, NS = "acme", "eng"
BILLING, PAY = "entity:service/billing", "entity:service/pay"
A, B, C = "entity:service/aa", "entity:service/bb", "entity:service/cc"
ACTOR = "human:ana@example.com"
SOURCE_ID = "0b3e4c1a-5d6f-4a7b-8c9d-0e1f2a3b4c5d"
STEPS = ["audit", "mark", "pair:same", "alias", "pair:decided"]


def _ms(row: PairRow) -> int:
    return round(as_aware_utc(row.decided_at or row.opened_at).timestamp() * 1000)


class _Scope:
    """The links read's scope: the namespaces its label condition is taken over, the
    mirrors it reads and the namespace each mirrored source's copies show."""

    def __init__(self) -> None:
        self.mirrors: tuple[str, ...] = ()
        self.plan = SimpleNamespace(sources={}, failed=False, unread=False)

    def label_targets(self) -> list[str]:
        return sorted({"docs", NS, *self.mirrors})


class Desk:
    """The pairs table (newest version per key), the commit steps taken, a step a test
    fails, the mention links, the items the caller may not read, the aliases each record
    owns, whether the caller administers the namespace (None: the check cannot be read),
    and the reads made."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.rows: dict[tuple[str, str, str, str, str], PairRow] = {}
        self.steps: list[str] = []
        self.failing = ""
        self.links_open = True
        self.mentions: list[entity_link_reads.MentionEnd] = []
        self.hidden: set[str] = set()
        self.scope = _Scope()
        self.tags: dict[str, list[str]] = {}
        self.owned: dict[str, list[str]] = {}
        self.window = False
        self.admin: bool | None = True
        self.audits: list[dict[str, Any]] = []
        self.alias_writes: list[tuple[dict[str, list[Any]], Any, frozenset[str]]] = []
        self.inserted: list[dict[str, Any]] = []
        self.pair_reads = 0
        self.gate_reads = 0
        self.reach_reads = 0
        self.mention_reads: list[tuple[list[str], int]] = []
        self.example_reads = 0
        self.counted: list[tuple[str, int]] = []

        async def fleet_at_cached(migration: int) -> bool:
            self.gate_reads += 1
            return world.fleet

        async def links_open() -> bool:
            return self.links_open

        async def load_entity_kinds(org: str, ns: str) -> dict[str, Any]:
            return world.specs.get(ns, {"service": SERVICE})

        async def pair_rows(org: str, ns: str, kind: str, left: str, right: str) -> list[PairRow]:
            self.pair_reads += 1
            return [
                r
                for r in self.rows.values()
                if (r.namespace, r.kind, *r.ends) == (ns, kind, left, right)
            ]

        async def in_force_on(
            org: str, ns: str, pairs: Sequence[tuple[str, str, str]]
        ) -> list[PairRow]:
            self.pair_reads += 1
            return [
                r
                for r in self.rows.values()
                if r.namespace == ns and (r.kind, *r.ends) in set(pairs) and r.in_force
            ]

        def naming(ns: str, kind: str, address: str) -> list[PairRow]:
            return [
                r
                for r in self.rows.values()
                if (r.namespace, r.kind) == (ns, kind) and address in r.ends
            ]

        async def history_rows(
            org: str,
            ns: str,
            kind: str,
            address: str,
            *,
            include_revoked: bool,
            before: Any,
            limit: int,
        ) -> list[PairRow]:
            self.pair_reads += 1
            rows = sorted(
                (
                    r
                    for r in naming(ns, kind, address)
                    if r.in_force or (r.decision_id and include_revoked)
                ),
                key=lambda r: (_ms(r), r.decision_id),
                reverse=True,
            )
            return [r for r in rows if before is None or (_ms(r), r.decision_id) < before][:limit]

        async def suggestions_naming(
            org: str, ns: str, kind: str, address: str, *, limit: int
        ) -> list[PairRow]:
            rows = [r for r in naming(ns, kind, address) if not r.decision_id]
            rows.sort(key=lambda r: (r.left, r.right))
            rows.sort(key=lambda r: r.opened_at, reverse=True)
            rows.sort(key=lambda r: r.state != "open")
            return rows[:limit]

        async def open_suggestion_forms(
            org: str,
            nss: Sequence[str],
            kinds: Sequence[str],
            forms: Sequence[str],
            *,
            skip: Any = (),
        ) -> set[str]:
            out: set[str] = set()
            for r in self.rows.values():
                if (
                    r.decision_id
                    or r.state != "open"
                    or (r.namespace, r.kind, *r.ends) in set(skip)
                ):
                    continue
                if r.namespace in nss and r.kind in kinds:
                    out.update(a for a in r.ends if a in forms)
            return out

        async def by_decision_id(org: str, ns: str, made: str) -> PairRow | None:
            self.pair_reads += 1
            return next(
                (r for r in self.rows.values() if r.namespace == ns and r.decision_id == made),
                None,
            )

        async def insert(rows: Sequence[dict[str, Any]]) -> None:
            for row in rows:
                read = entity_pairs.as_read(row)
                self._step(f"pair:{read.state}")
                self.inserted.append(row)
                spot = (read.namespace, read.kind, read.left, read.right, read.decision_id)
                if spot not in self.rows or read.version > self.rows[spot].version:
                    self.rows[spot] = read
            world.decisions = [r for r in self.rows.values() if r.in_force]

        async def emit_strict(op: str, **kw: Any) -> None:
            self._step("audit")
            self.audits.append(kw["subject"])

        async def land_identity_key(org: str, ns: str) -> None:
            self._step("mark")

        async def assert_aliases(
            org: str, ns: str, by_owner: dict[str, list[Any]], *, writer: Any, reasons: Any
        ) -> None:
            self._step("alias")
            self.alias_writes.append((by_owner, writer, reasons))
            for owner, assertions in by_owner.items():
                world.aliases = [a for a in world.aliases if a.owner_uri != owner]
                for s in assertions:
                    a = canonical(s.alias_address)
                    world.aliases.append(
                        entity_link_reads.AliasRow(
                            key(org, a), ns, a, s.canonical_address, owner, s.reason
                        )
                    )

        async def scope_for(org: str, ns: str) -> _Scope:
            return self.scope

        def mention_rows(
            keys: Sequence[int], targets: Sequence[str]
        ) -> list[link_store.MentionRow]:
            """The desk's mentions of `keys` in `targets`, in key order: a key's in the
            order the desk holds them."""
            rows = [
                link_store.MentionRow(m.namespace, m.owner_uri, m.end_key, i, "stated:text")
                for i, m in enumerate(self.mentions)
                if m.end_key in keys and m.namespace in targets
            ]
            return sorted(rows, key=lambda r: r.place)

        def past(rows: list[link_store.MentionRow], after: Any) -> list[link_store.MentionRow]:
            return rows if after is None else [r for r in rows if r.place > after.place]

        async def mention_ends(
            org: str,
            keys: Sequence[int],
            targets: Sequence[str],
            *,
            limit: int,
            after: link_store.MentionRow | None = None,
        ) -> list[link_store.MentionRow]:
            self.mention_reads.append((list(targets), limit))
            return past(mention_rows(keys, targets), after)[:limit]

        async def mention_examples(
            org: str,
            keys: Sequence[int],
            targets: Sequence[str],
            *,
            per_key: int,
            after: dict[int, link_store.MentionRow] | None = None,
        ) -> list[link_store.MentionRow]:
            self.example_reads += 1
            return [
                r
                for k in keys
                for r in past(mention_rows([k], targets), (after or {}).get(k))[:per_key]
            ]

        async def head_rows(org: str, wanted: Any) -> dict[tuple[str, str], dict[str, Any]]:
            return {
                (ns, uri): {"namespace": ns, "source_uri": uri, "tags": self.tags.get(uri, [])}
                for ns, uri in sorted(wanted)
            }

        async def visible(org: str, scope: Any, *, owners: Any) -> set[tuple[str, str]]:
            return {
                (h["namespace"], h["source_uri"])
                for h in owners
                if h["source_uri"] not in self.hidden
            }

        async def owned_alias_addresses(
            org: str, ns: str, owners: Sequence[str]
        ) -> dict[str, list[str]]:
            return {o: self.owned[o] for o in owners if o in self.owned}

        async def decisions_in_window(org: str, ns: str) -> bool:
            return self.window

        async def row_reach(org: str, ns: str, role: Any) -> bool | None:
            self.reach_reads += 1
            return self.admin

        monkeypatch.setattr(entity_address_decide, "fleet_at_cached", fleet_at_cached)
        monkeypatch.setattr(entity_address_decide, "load_entity_kinds", load_entity_kinds)
        monkeypatch.setattr(entity_address_decide, "row_reach", row_reach)
        monkeypatch.setattr(item_links_write, "links_open", links_open)
        monkeypatch.setattr(item_links_write, "assert_aliases", assert_aliases)
        monkeypatch.setattr(entity_pairs, "pair_rows", pair_rows)
        monkeypatch.setattr(entity_pairs, "in_force_on", in_force_on)
        monkeypatch.setattr(entity_pairs, "history_rows", history_rows)
        monkeypatch.setattr(entity_pairs, "suggestions_naming", suggestions_naming)
        monkeypatch.setattr(entity_pairs, "open_suggestion_forms", open_suggestion_forms)
        monkeypatch.setattr(
            entity_address_decide.metrics,
            "record_entity_suggestions",
            lambda state, n: self.counted.append((state, n)),
        )
        monkeypatch.setattr(entity_pairs, "by_decision_id", by_decision_id)
        monkeypatch.setattr(entity_pairs, "insert", insert)
        monkeypatch.setattr(audit, "emit_strict", emit_strict)
        monkeypatch.setattr(namespace_write_marks, "land_identity_key", land_identity_key)
        monkeypatch.setattr(item_links_read, "scope_for", scope_for)
        monkeypatch.setattr(item_links_read, "visible", visible)
        monkeypatch.setattr(item_links_read, "head_rows", head_rows)
        monkeypatch.setattr(link_store, "mention_ends", mention_ends)
        monkeypatch.setattr(link_store, "mention_examples", mention_examples)
        monkeypatch.setattr(entity_link_reads, "owned_alias_addresses", owned_alias_addresses)
        monkeypatch.setattr(identity_app, "decisions_in_window", decisions_in_window)

    def _step(self, name: str) -> None:
        self.steps.append(name)
        if self.failing == name:
            raise RuntimeError(f"{name} failed")

    def suggest(self, a: str, b: str, *, pair_kind: str = "mention_record") -> PairRow:
        """Hold an open suggestion on the pair (a, b)."""
        left, right = pair_ends(a, b)
        row = PairRow(
            namespace=NS,
            kind="service",
            left=left,
            right=right,
            decision_id="",
            pair_kind=pair_kind,
            state="open",
            name_score=0.8,
            shared_keys=("handle",),
            co_mentions=2,
            person_keys=(),
            keep="",
            reason="",
            opened_at=T0,
            decided_at=None,
            revoked_at=None,
            version=1,
            actor="process:entity-resolution",
            source_class="derived",
        )
        self.rows[(NS, "service", left, right, "")] = row
        return row

    def mention(self, address: str, *uris: str, ns: str = "docs") -> None:
        """Items of `ns` mentioning `address`."""
        self.mentions += [entity_link_reads.MentionEnd(ns, u, key(ORG, address)) for u in uris]

    def suggestion(self, a: str, b: str) -> PairRow:
        return self.rows[(NS, "service", *pair_ends(a, b), "")]


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:
    """A namespace admin of eng and ops deciding, with billing a record of eng."""
    with acting_as(
        principal(
            "admin", namespaces=("eng", "ops"), subject="Ana@Example.com", service_account=False
        )
    ):
        world = World(monkeypatch)
        world.records.append(_record(NS, "billing"))
        yield Desk(world, monkeypatch)


def _input(decision: str = "same", entity: str = PAY, other: str = BILLING, **kw: Any) -> Any:
    return EntityDecideInput(
        org=ORG, namespace=NS, decision=decision, entity=entity, other=other, **kw
    )


def _commit(decision: str = "same", entity: str = PAY, other: str = BILLING, **kw: Any) -> Any:
    return _input(decision, entity, other, dry_run=False, reason="one service", **kw)


def _reason(e: pytest.ExceptionInfo[Exception]) -> tuple[str, str | None]:
    extra = getattr(e.value, "extra", {})
    return extra.get("reason", ""), extra.get("field")


@pytest.mark.parametrize(
    ("fields", "want"),
    [
        ({"other": "billing"}, ("address_and_name", "other")),
        ({"entity": "pay"}, ("address_and_name", "entity")),
        ({"decision": "not_entity", "other": ""}, ("decision_not_allowed", "decision")),
        ({"entity": "entity:service/"}, ("address_invalid", "entity")),
        ({"other": "entity:person/billing"}, ("kind_mismatch", "other")),
        ({"other": PAY}, ("pair_invalid", "other")),
        ({"decision": "revoke", "other": ""}, ("field_missing", "other")),
        ({"decision": "different", "keep": "other"}, ("field_not_allowed", "keep")),
        ({"dry_run": False}, ("reason_missing", "reason")),
    ],
)
async def test_a_request_the_fields_refuse_reads_and_writes_nothing(
    desk: Desk, fields: dict[str, Any], want: tuple[str, str]
) -> None:
    sent = {"decision": "same", "entity": PAY, "other": BILLING} | fields
    with pytest.raises(ValidationError) as e:
        await entity_decide.handle_entity_decide(EntityDecideInput(org=ORG, namespace=NS, **sent))
    assert _reason(e) == want
    assert (desk.steps, desk.pair_reads, desk.world.key_reads) == ([], 0, [])


async def test_a_kind_the_namespace_lacks_or_a_pair_with_no_record_is_refused(
    desk: Desk,
) -> None:
    desk.world.specs[NS] = {}
    with pytest.raises(ValidationError) as e:
        await entity_decide.handle_entity_decide(_input())
    assert _reason(e) == ("kind_unknown", "entity")
    desk.world.specs.clear()
    with pytest.raises(ValidationError) as e:
        await entity_decide.handle_entity_decide(_input(other="entity:service/nowhere"))
    assert _reason(e) == ("pair_invalid", "other")
    with pytest.raises(ValidationError) as e:
        await entity_decide.handle_entity_decide(_input(keep="entity"))
    assert _reason(e) == ("keep_invalid", "keep")
    assert desk.steps == []


@pytest.mark.parametrize("closed", ["fleet", "links"])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_nothing_is_decided_before_every_replica_holds_pairs_and_writes_links(
    desk: Desk, closed: str, dry_run: bool
) -> None:
    desk.suggest(PAY, BILLING)
    if closed == "fleet":
        desk.world.fleet = False
    else:
        desk.links_open = False
    sent = _input() if dry_run else _commit()
    with pytest.raises(OverloadedError) as e:
        await entity_decide.handle_entity_decide(sent)
    assert e.value.extra["reason"] == "rollout_incomplete"
    with pytest.raises(OverloadedError):
        await entity_decide.handle_entity_decide(
            sent.model_copy(update={"decision": "revoke", "keep": None})
        )
    assert (desk.steps, desk.pair_reads) == ([], 0)


async def test_a_dry_run_lists_the_readable_mentions_now_and_with_the_decision(
    desk: Desk,
) -> None:
    desk.suggest(PAY, BILLING)
    desk.mention(PAY, "kb://docs/a.md", "kb://docs/b.md", "kb://docs/secret.md")
    desk.hidden.add("kb://docs/secret.md")
    got = await entity_decide.handle_entity_decide(_input(allow_unknown=True))
    made = decision_id(ORG, NS, "same", [BILLING, PAY], BILLING, 1)
    assert (got.applied, got.decision_id, got.address_decision) == (False, None, None)
    assert got.warnings == ["allow_unknown_ignored"]
    assert [(r.item, r.namespace, r.address) for r in got.re_resolved] == [
        ("kb://docs/a.md", "docs", PAY),
        ("kb://docs/b.md", "docs", PAY),
    ]
    assert {r.before.outcome for r in got.re_resolved} == {"suggested"}
    after = got.re_resolved[0].after
    assert (after.targets, after.strength, after.outcome, after.rule) == (
        [BILLING],
        "strong",
        "exact",
        f"decision:{made}",
    )
    assert (got.re_resolved_total, got.re_resolved_capped) == (2, False)
    assert desk.mention_reads == [(["docs", NS], entity_address_decide.MENTIONS_READ)]
    assert desk.steps == []
    assert desk.suggestion(PAY, BILLING).state == "open"


async def test_a_dry_run_counts_and_caps_over_the_links_the_caller_may_read_alone(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 5)
    monkeypatch.setattr(entity_address_decide, "RE_RESOLVED_SHOWN", 2)
    desk.mention(PAY, *(f"kb://docs/{i}.md" for i in range(7)))
    got = await entity_decide.handle_entity_decide(_input())
    assert (len(got.re_resolved), got.re_resolved_total, got.re_resolved_capped) == (2, 4, True)
    assert desk.mention_reads == [(["docs", NS], 5)]
    # A link the caller may not read takes no place: the read reads on past it, and the
    # answer is the one where the link does not exist, so the flag tells nothing of it.
    desk.hidden.add("kb://docs/0.md")
    desk.mention_reads.clear()
    got = await entity_decide.handle_entity_decide(_input())
    assert [r.item for r in got.re_resolved] == ["kb://docs/1.md", "kb://docs/2.md"]
    assert (got.re_resolved_total, got.re_resolved_capped) == (4, True)
    # One page more, of the one link still wanting, read as one check's worth of rows.
    assert desk.mention_reads == [(["docs", NS], 5), (["docs", NS], 64)]
    # Four of the seven hidden: three links it may read, short of the limit, so not capped.
    desk.hidden.update({"kb://docs/1.md", "kb://docs/2.md", "kb://docs/3.md"})
    got = await entity_decide.handle_entity_decide(_input())
    assert [r.item for r in got.re_resolved] == ["kb://docs/4.md", "kb://docs/5.md"]
    assert (got.re_resolved_total, got.re_resolved_capped) == (3, False)
    # A read short of its limit counts every link it resolves differently.
    desk.hidden.clear()
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 8)
    got = await entity_decide.handle_entity_decide(_input())
    assert (len(got.re_resolved), got.re_resolved_total, got.re_resolved_capped) == (2, 7, False)


async def test_a_dry_run_sizes_each_later_page_by_the_share_of_links_it_admitted(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run whose check admits few links reads on a page sized by the
    links still wanting alone, one round trip after another: each later page reads the
    links still wanting times the rows read per link admitted, up to the bound."""
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 5)
    monkeypatch.setattr(entity_link_reads, "PAGE_ROWS_MIN", 1)
    monkeypatch.setattr(entity_link_reads, "PAGE_ROWS_MAX", 16)
    uris = [f"kb://docs/{i}.md" for i in range(100)]
    desk.mention(PAY, *uris)
    desk.hidden.update(u for i, u in enumerate(uris) if i % 10)
    got = await entity_decide.handle_entity_decide(_input())
    assert (got.re_resolved_total, got.re_resolved_capped) == (4, True)
    # 1 of 5 rows admitted, 4 wanting: 20 rows, bounded to 16; then 3 of 21, 2 wanting:
    # 14 rows; then 4 of 35, 1 wanting: 9 rows, which hold the fifth.
    assert [n for _, n in desk.mention_reads] == [5, 16, 14, 9]


async def test_the_pages_past_a_failed_plan_read_no_mirror(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run's pages after its access plan failed still read the mirrors,
    where the check then admits no copy: the answer is the same, from the ordinary
    namespaces' rows alone."""
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 3)
    desk.scope.mirrors = ("mirror",)
    desk.mention(PAY, "kb://docs/0.md", "kb://docs/1.md")
    desk.mention(PAY, *(f"kb://docs/{i}.md#{SOURCE_ID}" for i in range(4)), ns="mirror")
    seen = item_links_read.visible

    async def failing(org: str, scope: Any, *, owners: Any) -> set[tuple[str, str]]:
        scope.plan.failed = True  # the check of the first copies could not be read
        return {a for a in await seen(org, scope, owners=owners) if a[0] != "mirror"}

    monkeypatch.setattr(item_links_read, "visible", failing)
    got = await entity_decide.handle_entity_decide(_input())
    assert (got.re_resolved_total, got.re_resolved_capped) == (2, False)
    assert desk.mention_reads == [(sorted(["docs", NS, "mirror"]), 3), (["docs", NS], 64)]


def _slow_pages(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Each page of the store read `name` takes longer than one read may run: the
    caller-shaped ceiling is a second, and each page moves the reads' clock two."""
    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", 1.0)
    now = [0.0]
    monkeypatch.setattr(entity_link_reads, "_clock", lambda: now[0])
    read = getattr(link_store, name)

    async def slow(*args: Any, **kw: Any) -> Any:
        now[0] += 2.0
        return await read(*args, **kw)

    monkeypatch.setattr(link_store, name, slow)


async def test_a_dry_run_whose_pages_run_past_one_read_s_time_answers_its_preview_unread(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pages a dry run reads past links the caller may not read have no
    bound, or when past it the call is refused: a page that would start past the time one
    caller-shaped read may run leaves the preview unread, and `degraded` says so."""
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 5)
    _slow_pages(monkeypatch, "mention_ends")
    desk.mention(PAY, *(f"kb://docs/{i}.md" for i in range(7)))
    with degradations.scoped():
        # One page holds the links: no later page starts.
        got = await entity_decide.handle_entity_decide(_input())
        assert (got.re_resolved_total, got.re_resolved_capped) == (4, True)
        assert degradations.current() == []
        desk.hidden.add("kb://docs/0.md")
        got = await entity_decide.handle_entity_decide(_input())
        assert (got.re_resolved, got.re_resolved_total, got.re_resolved_capped) == (
            None,
            None,
            False,
        )
        assert degradations.current() == ["identity: mention_preview_unread"]


def _bare(v: Any) -> Any:
    """`v` with its versions and times left out."""
    if isinstance(v, dict):
        return {k: _bare(x) for k, x in v.items() if k != "version" and not isinstance(x, datetime)}
    if isinstance(v, list | tuple):
        return [_bare(x) for x in v]
    return v


async def _decided_writes(desk: Desk, monkeypatch: pytest.MonkeyPatch, *, slow: bool) -> Any:
    """A commit, then its revoke, of `same` on an address seven items mention, one of which
    the admin may not read, with each page of the preview's read past one read's time when
    `slow`: per write, its steps, what it answered, the `degraded` notes and what it wrote,
    its versions and times aside."""
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 5)
    desk.suggest(PAY, BILLING)
    desk.mention(PAY, *(f"kb://docs/{i}.md" for i in range(7)))
    desk.hidden.add("kb://docs/0.md")
    if slow:
        _slow_pages(monkeypatch, "mention_ends")
    out = []
    for decision in ("same", "revoke"):
        desk.steps, desk.inserted, desk.audits, desk.alias_writes = [], [], [], []
        with degradations.scoped():
            got = await entity_decide.handle_entity_decide(_commit(decision))
            notes = degradations.current()
        written = _bare([desk.inserted, desk.audits, desk.alias_writes])
        out.append((desk.steps, got.applied, got.re_resolved_total, notes, written))
    return out


async def test_a_commit_and_a_revoke_past_the_preview_s_time_write_and_answer_it_unread(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin cannot commit or revoke a decision on an address many items
    the admin may not read mention, when what either writes differs from the write whose
    preview was read, or when the answer reads as whole: the preview's read runs out of
    time, the write it does not decide lands as it does when read, and `degraded` names
    the preview unread."""
    read = await _decided_writes(desk, monkeypatch, slow=False)
    world = World(monkeypatch)
    world.records.append(_record(NS, "billing"))
    past = await _decided_writes(Desk(world, monkeypatch), monkeypatch, slow=True)
    revoke_steps = ["audit", "mark", "pair:same", "alias", "pair:open"]
    assert [r[:4] for r in read] == [(STEPS, True, 4, []), (revoke_steps, True, 4, [])]
    unread = ["identity: mention_preview_unread"]
    assert [r[:4] for r in past] == [
        (STEPS, True, None, unread),
        (revoke_steps, True, None, unread),
    ]
    assert [r[4] for r in past] == [r[4] for r in read]
    assert all(r[4][0] and r[4][1] and r[4][2] for r in read)


class _Check:
    """A stand-in for `OwnerCheck`: it admits the items of `admitted`, reads its pages in
    the `docs` namespace, and records whether each call ran as private work."""

    def __init__(self, *admitted: tuple[str, str]) -> None:
        self.admitted = set(admitted)
        self.private: list[bool] = []

    async def __call__(self, owners: Any) -> set[tuple[str, str]]:
        self.private.append(codes_only())
        return {a for a in owners if a in self.admitted}

    def targets(self) -> list[str]:
        return ["docs"]


def _rows(k: int, n: int) -> list[link_store.MentionRow]:
    """`n` mentions of the key `k` in key order, each by its own item."""
    return [
        link_store.MentionRow("docs", f"kb://docs/{k}-{i}.md", k, i, "stated:text")
        for i in range(n)
    ]


def _past(rows: list[link_store.MentionRow], after: Any) -> list[link_store.MentionRow]:
    return rows if after is None else rows[after.other_key + 1 :]


async def test_the_mention_reads_run_their_statements_and_checks_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page's statement, or the check of the items it read, counts in the
    request's work: in either read, both run as private work."""
    rows = _rows(7, 200)
    private: list[bool] = []

    async def mention_ends(*_: Any, limit: int, after: Any = None) -> Any:
        private.append(codes_only())
        return _past(rows, after)[:limit]

    async def mention_examples(*_: Any, per_key: int, after: Any = None) -> Any:
        private.append(codes_only())
        return _past(rows, (after or {}).get(7))[:per_key]

    monkeypatch.setattr(link_store, "mention_ends", mention_ends)
    monkeypatch.setattr(link_store, "mention_examples", mention_examples)
    found = entity_link_reads.MentionEnd("docs", "kb://docs/7-150.md", 7)
    check = _Check(("docs", found.owner_uri))
    assert await entity_link_reads.mention_ends(ORG, [7], check, limit=1) == ([found], True)
    assert await entity_link_reads.mention_examples(ORG, [7], check) == ({7: found}, True)
    # Each read paged past refused items, and every page and check ran privately.
    assert len(private) > 2 and all(private)
    assert len(check.private) > 2 and all(check.private)


class _Unverified(_Check):
    """A check whose reads failed: it refuses every item, as one it could not verify."""

    async def __call__(self, owners: Any) -> set[tuple[str, str]]:
        note_answered_unverified()
        return set()


@pytest.mark.parametrize("read", ["mention_ends", "mention_examples"])
async def test_a_check_that_refused_on_a_failed_read_marks_the_request(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when the private work a page runs as drops the mark of a check that refused
    an item because a read it needed failed: the answer it left the item out of is the
    server's, as for any check that could not verify (`note_answered_unverified`)."""
    rows = _rows(7, 3)

    async def mention_ends(*_: Any, limit: int, after: Any = None) -> Any:
        return _past(rows, after)[:limit]

    async def mention_examples(*_: Any, per_key: int, after: Any = None) -> Any:
        return _past(rows, (after or {}).get(7))[:per_key]

    monkeypatch.setattr(link_store, "mention_ends", mention_ends)
    monkeypatch.setattr(link_store, "mention_examples", mention_examples)
    with request_work.bind(request_work.RequestWork()):
        if read == "mention_ends":
            got: Any = await entity_link_reads.mention_ends(ORG, [7], _Unverified(), limit=5)
            assert got == ([], False)
        else:
            got = await entity_link_reads.mention_examples(ORG, [7], _Unverified())
            assert got == ({}, True)
        assert answered_unverified()


async def test_an_example_read_past_its_time_answers_the_keys_it_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an example read's pages past items the caller may not read have no
    bound: a key still reading when a page would start past the time one read may run
    is left out, and the read says it did not end."""
    sent: list[list[int]] = []
    rows = {7: _rows(7, 500), 8: _rows(8, 2)}

    async def mention_examples(
        org: str, keys: list[int], targets: list[str], *, per_key: int, after: Any = None
    ) -> list[link_store.MentionRow]:
        sent.append(sorted(keys))
        return [r for k in keys for r in _past(rows[k], (after or {}).get(k))[:per_key]]

    monkeypatch.setattr(link_store, "mention_examples", mention_examples)
    _slow_pages(monkeypatch, "mention_examples")
    check = _Check(("docs", "kb://docs/8-1.md"))
    got = await entity_link_reads.mention_examples(ORG, [7, 8], check)
    assert got == ({8: entity_link_reads.MentionEnd("docs", "kb://docs/8-1.md", 8)}, False)
    assert sent == [[7, 8]]


async def test_a_commit_writes_audit_key_decision_alias_and_suggestion_in_order(
    desk: Desk,
) -> None:
    desk.suggest(PAY, BILLING)
    desk.mention(PAY, "kb://docs/a.md")
    got = await entity_decide.handle_entity_decide(_commit())
    made = decision_id(ORG, NS, "same", [BILLING, PAY], BILLING, 1)
    assert desk.steps == STEPS
    assert (got.applied, got.decision_id) == (True, made)
    view = got.address_decision
    assert view is not None
    assert (view.decision, view.left, view.right, view.keep, view.pair_kind, view.actor) == (
        "same",
        BILLING,
        PAY,
        BILLING,
        "mention_record",
        ACTOR,
    )
    assert desk.audits[0]["decision_id"] == made
    assert desk.audits[0]["pair_kind"] == "mention_record"
    [(by_owner, writer, reasons)] = desk.alias_writes
    [assertion] = by_owner[f"decision:{made}"]
    assert (assertion.alias_address, assertion.canonical_address) == (PAY, BILLING)
    assert writer == entity_address_decide.DECISION_WRITER
    assert reasons == {AliasReason.LOOKUP_FORM.value}
    decision_row, suggestion_row = desk.inserted
    assert (decision_row["actor"], decision_row["source_class"]) == (ACTOR, "asserted")
    assert (suggestion_row["state"], suggestion_row["actor"], suggestion_row["source_class"]) == (
        "decided",
        "process:entity-decision",
        "derived",
    )
    assert suggestion_row["shared_keys"] == ["handle"]
    assert desk.counted == [("decided", 1)]
    resolved = await entity_read.resolve(ORG, [PAY])
    assert resolved[PAY].targets == (BILLING,)
    assert resolved[PAY].rule == f"decision:{made}"


@pytest.mark.parametrize("failing", ["audit", "mark", "pair:same", "alias", "pair:decided"])
async def test_each_commit_step_is_fatal_and_a_retry_writes_the_same_decision(
    desk: Desk, failing: str
) -> None:
    desk.suggest(PAY, BILLING)
    desk.failing = failing
    with pytest.raises(BackendUnavailableError) as e:
        await entity_decide.handle_entity_decide(_commit())
    assert desk.steps == STEPS[: STEPS.index(failing) + 1]
    assert bool(e.value.extra.get("outcome_unknown")) is (failing != "audit")
    desk.failing, desk.steps = "", []
    got = await entity_decide.handle_entity_decide(_commit())
    landed = STEPS.index(failing) > STEPS.index("pair:same")
    assert got.applied is not landed
    assert got.decision_id == decision_id(ORG, NS, "same", [BILLING, PAY], BILLING, 1)
    assert desk.steps == (["mark", "alias", "pair:decided"] if landed else STEPS)
    assert desk.suggestion(PAY, BILLING).state == "decided"
    assert len([a for a in desk.world.aliases if a.owner_uri.startswith("decision:")]) == 1
    assert desk.counted == [("decided", 1)]


async def test_a_decision_in_force_made_again_writes_no_audit_or_decision_row(
    desk: Desk,
) -> None:
    desk.suggest(PAY, BILLING)
    first = await entity_decide.handle_entity_decide(_commit())
    desk.steps = []
    preview = await entity_decide.handle_entity_decide(_input())
    assert (preview.applied, preview.decision_id, desk.steps) == (False, first.decision_id, [])
    again = await entity_decide.handle_entity_decide(_commit())
    assert (again.applied, again.decision_id) == (False, first.decision_id)
    assert "already in force" in again.next
    assert desk.steps == ["mark", "alias"]


async def test_another_decision_in_force_on_the_pair_blocks_with_its_id(desk: Desk) -> None:
    first = await entity_decide.handle_entity_decide(_commit())
    desk.steps = []
    for sent in (_input("different"), _commit("different")):
        with pytest.raises(PreconditionFailedError) as e:
            await entity_decide.handle_entity_decide(sent)
        assert e.value.extra["reason"] == "blocking_decisions"
        [held] = e.value.extra["blocking_decisions"]
        assert (held["decision_id"], held["decision"], held["names"], held["actor"]) == (
            first.decision_id,
            "same",
            [BILLING, PAY],
            ACTOR,
        )
    assert desk.steps == []


async def test_a_revoke_tombstones_the_alias_and_opens_the_suggestion_again(desk: Desk) -> None:
    desk.suggest(PAY, BILLING)
    desk.mention(PAY, "kb://docs/a.md")
    first = await entity_decide.handle_entity_decide(_commit())
    desk.steps, desk.inserted = [], []
    preview = await entity_decide.handle_entity_decide(_input("revoke"))
    assert (preview.applied, preview.decision_id, desk.steps) == (False, first.decision_id, [])
    [moved] = preview.re_resolved
    assert (moved.before.targets, moved.after.outcome) == ([BILLING], "suggested")
    got = await entity_decide.handle_entity_decide(_commit("revoke"))
    assert desk.steps == ["audit", "mark", "pair:same", "alias", "pair:open"]
    assert desk.counted[-1] == ("reopened", 1)
    assert got.applied and got.address_decision is not None
    assert got.address_decision.revoked_by == ACTOR
    assert got.address_decision.revoke_reason == "one service"
    assert desk.alias_writes[-1][0] == {f"decision:{first.decision_id}": []}
    assert desk.suggestion(PAY, BILLING).state == "open"
    assert (await entity_read.resolve(ORG, [PAY]))[PAY].outcome == moved.after.outcome
    desk.steps = []
    again = await entity_decide.handle_entity_decide(_commit("revoke"))
    assert (again.applied, "already revoked" in again.next) == (False, True)
    assert desk.steps == ["mark", "alias"]
    remade = await entity_decide.handle_entity_decide(_commit())
    assert remade.decision_id == decision_id(ORG, NS, "same", [BILLING, PAY], BILLING, 2)
    with pytest.raises(NotFoundError):
        await entity_decide.handle_entity_decide(
            _commit("revoke", entity=A, other="entity:service/zz")
        )


@pytest.mark.parametrize("failing", ["alias", "pair:open"])
async def test_a_revoke_that_failed_after_its_row_landed_is_finished_by_its_retry(
    desk: Desk, failing: str
) -> None:
    """Fails when the retry of a revoke whose revoked row landed before a later step failed
    leaves the decision's alias live or the suggestion settled, or does not count the
    suggestion it opens again."""
    desk.suggest(PAY, BILLING)
    desk.mention(PAY, "kb://docs/a.md")
    first = await entity_decide.handle_entity_decide(_commit())
    desk.failing = failing
    with pytest.raises(BackendUnavailableError) as e:
        await entity_decide.handle_entity_decide(_commit("revoke"))
    assert e.value.extra.get("outcome_unknown") is True
    desk.failing, desk.steps = "", []
    again = await entity_decide.handle_entity_decide(_commit("revoke"))
    assert (again.applied, "already revoked" in again.next) == (False, True)
    assert desk.steps == ["mark", "alias", "pair:open"]
    assert desk.alias_writes[-1][0] == {f"decision:{first.decision_id}": []}
    assert desk.suggestion(PAY, BILLING).state == "open"
    assert (await entity_read.resolve(ORG, [PAY]))[PAY].rule != f"decision:{first.decision_id}"
    assert desk.counted == [("decided", 1), ("reopened", 1)]


async def test_a_different_on_a_mention_previews_what_the_read_answers_after_it(
    desk: Desk,
) -> None:
    desk.suggest(PAY, BILLING)
    desk.mention(PAY, "kb://docs/a.md")
    preview = await entity_decide.handle_entity_decide(_input("different"))
    [moved] = preview.re_resolved
    assert (moved.before.outcome, moved.after.outcome) == ("suggested", "unresolved")
    await entity_decide.handle_entity_decide(_commit("different"))
    assert desk.suggestion(PAY, BILLING).state == "decided"
    assert (await entity_read.resolve(ORG, [PAY]))[PAY].outcome == moved.after.outcome


async def test_a_mention_another_suggestion_still_names_is_not_listed_as_moved(
    desk: Desk,
) -> None:
    desk.world.records.append(_record(NS, "payments"))
    desk.suggest(PAY, BILLING)
    desk.suggest(PAY, "entity:service/payments")
    desk.mention(PAY, "kb://docs/a.md")
    got = await entity_decide.handle_entity_decide(_input("different"))
    assert (got.re_resolved, got.re_resolved_total, got.re_resolved_capped) == ([], 0, False)


async def test_a_dry_run_names_a_mirrored_copy_as_the_links_read_names_it(desk: Desk) -> None:
    desk.scope.mirrors = ("mirror",)
    desk.scope.plan.sources = {("mirror", SOURCE_ID): "docs"}
    copy = f"kb://docs/a.md#{SOURCE_ID}"
    desk.tags[copy] = [f"source-id:{SOURCE_ID}"]
    desk.mention(PAY, copy, ns="mirror")
    got = await entity_decide.handle_entity_decide(_input())
    [moved] = got.re_resolved
    assert (moved.item, moved.namespace, moved.address) == ("kb://docs/a.md", "docs", PAY)


async def test_a_stale_revoke_leaves_the_suggestion_another_decision_settled(desk: Desk) -> None:
    desk.suggest(PAY, BILLING)
    first = await entity_decide.handle_entity_decide(_commit())
    await entity_decide.handle_entity_decide(_commit("revoke"))
    second = await entity_decide.handle_entity_decide(_commit("different"))
    assert desk.suggestion(PAY, BILLING).state == "decided"
    desk.steps = []
    stale = EntityDecideInput(
        org=ORG,
        namespace=NS,
        decision="revoke",
        decision_id=first.decision_id,
        dry_run=False,
        reason="one service",
    )
    again = await entity_decide.handle_entity_decide(stale)
    assert (again.applied, again.decision_id) == (False, first.decision_id)
    assert desk.steps == ["mark", "alias"]
    assert desk.suggestion(PAY, BILLING).state == "decided"
    assert [r.decision_id for r in desk.rows.values() if r.in_force] == [second.decision_id]


async def test_a_record_of_another_namespace_the_caller_holds_is_read_as_none(desk: Desk) -> None:
    alone = await entity_decide.handle_entity_decide(_input())
    desk.world.records.append(_record("ops", "pay"))
    desk.world.key_reads.clear()
    beside = await entity_decide.handle_entity_decide(_input())
    assert beside.model_dump() == alone.model_dump()
    assert {tuple(nss) for nss, _, _ in desk.world.key_reads} == {(NS,)}
    made = await entity_decide.handle_entity_decide(_commit())
    assert made.address_decision is not None
    assert (made.address_decision.pair_kind, made.address_decision.keep) == (
        "mention_record",
        BILLING,
    )
    assert made.decision_id == decision_id(ORG, NS, "same", [BILLING, PAY], BILLING, 1)
    # Two records of another namespace answer as two addresses naming no record.
    desk.world.records += [_record("ops", "aa"), _record("ops", "bb")]
    refusals = []
    for pair in ((A, B), ("entity:service/xa", "entity:service/xb")):
        with pytest.raises(ValidationError) as e:
            await entity_decide.handle_entity_decide(_input(entity=pair[0], other=pair[1]))
        refusals.append((str(e.value), _reason(e)))
    assert refusals[0] == refusals[1]
    assert refusals[0][1] == ("pair_invalid", "other")


@pytest.mark.parametrize("by_id", [False, True])
async def test_a_revoke_checks_the_rollout_gates_once(desk: Desk, by_id: bool) -> None:
    first = await entity_decide.handle_entity_decide(_commit())
    desk.gate_reads = 0
    sent = (
        EntityDecideInput(org=ORG, namespace=NS, decision="revoke", decision_id=first.decision_id)
        if by_id
        else _input("revoke")
    )
    got = await entity_decide.handle_entity_decide(sent)
    assert (got.decision_id, desk.gate_reads) == (first.decision_id, 1)


async def test_a_revoke_by_id_reaches_an_address_decision_and_no_other(desk: Desk) -> None:
    first = await entity_decide.handle_entity_decide(_commit())
    sent = EntityDecideInput(
        org=ORG,
        namespace=NS,
        decision="revoke",
        decision_id=first.decision_id,
        dry_run=False,
        reason="two services",
    )
    got = await entity_decide.handle_entity_decide(sent)
    assert got.applied and got.decision_id == first.decision_id
    reads = desk.pair_reads
    assert (
        await entity_address_decide.by_decision_id(sent.model_copy(update={"decision_id": "d-1"}))
        is None
    )
    assert desk.pair_reads == reads
    unknown = sent.model_copy(update={"decision_id": "00000000-0000-4000-8000-000000000000"})
    assert await entity_address_decide.by_decision_id(unknown) is None


async def test_a_call_on_entity_addresses_is_held_to_their_budget(desk: Desk) -> None:
    """Fails when a decision, a revoke by id or a history on entity addresses is judged
    by the name branch's budget, which prices none of their reads."""
    shapes = []
    note_budget_shape("")
    first = await entity_decide.handle_entity_decide(_commit())
    shapes.append(current_budget_shape())
    note_budget_shape("")
    await entity_decide.handle_entity_decide(
        EntityDecideInput(org=ORG, namespace=NS, decision="revoke", decision_id=first.decision_id)
    )
    shapes.append(current_budget_shape())
    note_budget_shape("")
    await entity_history.handle_entity_history(
        EntityHistoryInput(org=ORG, namespace=NS, entity=BILLING)
    )
    shapes.append(current_budget_shape())
    assert shapes == [entity_address_decide.ADDRESSES_SHAPE] * 3
    for op in ("entity.decide", "entity.history"):
        assert (
            OP_SHAPE_BUDGETS_P99_MS[op][entity_address_decide.ADDRESSES_SHAPE]
            > (OP_BUDGETS_P99_MS[op])
        )


async def test_a_same_on_two_records_joins_those_two_and_never_through_a_third(
    desk: Desk,
) -> None:
    desk.world.records += [_record(NS, "aa"), _record(NS, "bb"), _record(NS, "cc")]
    for a, b in ((A, B), (B, C)):
        got = await entity_decide.handle_entity_decide(_commit(entity=a, other=b))
        assert got.address_decision is not None
        assert (got.address_decision.pair_kind, got.address_decision.keep) == ("record_record", b)
    joined = await entity_read.joined(ORG, [A, B, C])
    assert joined == {A: [B], B: [A, C], C: [B]}
    # No alias: a decision on two records answers through the reads of its row.
    assert desk.alias_writes == []


async def test_a_same_on_two_records_previews_the_mentions_of_the_aliases_they_own(
    desk: Desk,
) -> None:
    desk.world.records += [_record(NS, "aa"), _record(NS, "bb")]
    for target in (A, B):
        desk.world.alias(NS, PAY, target, AliasReason.EXTERNAL_KEY)
    desk.owned = {A: [PAY], B: [PAY]}
    desk.mention(PAY, "kb://docs/a.md")
    # A mention of a record's own address resolves to it before and after: not listed.
    desk.mention(A, "kb://docs/own.md")
    got = await entity_decide.handle_entity_decide(_input(entity=A, other=B, keep="entity"))
    made = decision_id(ORG, NS, "same", [A, B], A, 1)
    assert (got.re_resolved_total, got.re_resolved_capped) == (1, False)
    [moved] = got.re_resolved
    assert (moved.before.targets, moved.before.outcome) == ([A, B], "tied")
    assert (moved.after.targets, moved.after.outcome, moved.after.rule) == (
        [A],
        "exact",
        f"decision:{made}",
    )


async def test_a_same_partner_the_record_read_no_longer_serves_is_not_joined(desk: Desk) -> None:
    desk.world.records += [_record(NS, "aa"), _record(NS, "bb")]
    await entity_decide.handle_entity_decide(_commit(entity=A, other=B))
    assert (await entity_read.joined(ORG, [A]))[A] == [B]
    # Retired past the window, or removed: the record read serves it no more.
    desk.world.records = [r for r in desk.world.records if r.key != "bb"]
    assert (await entity_read.joined(ORG, [A]))[A] == []
    [served] = (await entity_read.served_records(ORG, [A])).values()
    assert (await entity_read.describe_served(ORG, served)).joined == ()


async def test_a_different_keeps_apart_two_records_a_verified_key_joins(desk: Desk) -> None:
    held = [_mk("handle", "t-1")]
    desk.world.records += [_record(NS, "aa", match=held), _record(NS, "bb", match=held)]
    assert (await entity_read.joined(ORG, [A]))[A] == [B]
    await entity_decide.handle_entity_decide(_commit("different", entity=A, other=B))
    assert (await entity_read.joined(ORG, [A]))[A] == []
    assert desk.steps[:3] == ["audit", "mark", "pair:different"]


def _id(day: int) -> str:
    return f"00000000-0000-4000-8000-0000000000{day:02d}"


def _decided(other: str, *, day: int, revoked: bool = False) -> PairRow:
    left, right = pair_ends(BILLING, other)
    at = datetime(2026, 5, day)
    return PairRow(
        namespace=NS,
        kind="service",
        left=left,
        right=right,
        decision_id=_id(day),
        pair_kind="mention_record",
        state="same",
        name_score=0.0,
        shared_keys=(),
        co_mentions=0,
        person_keys=(),
        keep=BILLING,
        reason="",
        opened_at=at,
        decided_at=at,
        revoked_at=at if revoked else None,
        version=1,
        actor=ACTOR,
        revoked_by=ACTOR if revoked else "",
    )


async def test_the_history_of_an_address_lists_its_decisions_newest_first(desk: Desk) -> None:
    for day, revoked in ((1, False), (2, True), (3, False)):
        row = _decided(f"entity:service/n{day}", day=day, revoked=revoked)
        desk.rows[(NS, "service", row.left, row.right, row.decision_id)] = row
    desk.suggest("entity:service/n9", BILLING)
    desk.window = True

    async def history(**kw: Any) -> Any:
        return await entity_history.handle_entity_history(
            EntityHistoryInput(org=ORG, namespace=NS, entity=BILLING, **kw)
        )

    first = await history(limit=1, include_revoked=True)
    assert [d.decision_id for d in first.address_decisions] == [_id(3)]
    [pair] = first.address_suggestions or []
    assert (pair.left_view.end, pair.right_view.end) == ("record", "mention")
    second = await history(limit=1, include_revoked=True, cursor=first.next_cursor)
    assert [d.decision_id for d in second.address_decisions] == [_id(2)]
    assert second.address_decisions[0].revoked_by == ACTOR
    assert second.address_suggestions is None
    live = await history(limit=10, include_revoked=False)
    assert [d.decision_id for d in live.address_decisions] == [_id(3), _id(1)]
    desk.admin = False
    assert (await history(limit=10)).address_suggestions is None
    with pytest.raises(ValidationError) as e:
        await history(only="decisions")
    assert _reason(e) == ("field_not_allowed", "only")


async def test_an_unread_admin_check_leaves_the_suggestions_out_and_marks_the_request(
    desk: Desk,
) -> None:
    row = _decided("entity:service/n1", day=1)
    desk.rows[(NS, "service", row.left, row.right, row.decision_id)] = row
    desk.suggest("entity:service/n9", BILLING)
    desk.admin = None
    with request_work.bind(request_work.RequestWork()), degradations.scoped():
        got = await entity_history.handle_entity_history(
            EntityHistoryInput(org=ORG, namespace=NS, entity=BILLING, limit=5)
        )
        assert answered_unverified()
        assert degradations.current() == ["identity: address_suggestions_unverified"]
    assert [d.decision_id for d in got.address_decisions or []] == [_id(1)]
    assert got.address_suggestions is None


async def test_a_later_page_asks_no_admin_check_and_marks_nothing(desk: Desk) -> None:
    for day in (1, 2):
        row = _decided(f"entity:service/n{day}", day=day)
        desk.rows[(NS, "service", row.left, row.right, row.decision_id)] = row
    desk.suggest("entity:service/n9", BILLING)
    first = await entity_history.handle_entity_history(
        EntityHistoryInput(org=ORG, namespace=NS, entity=BILLING, limit=1)
    )
    assert first.next_cursor and desk.reach_reads == 1
    desk.admin = None  # a check asked now would mark the request
    with request_work.bind(request_work.RequestWork()), degradations.scoped():
        second = await entity_history.handle_entity_history(
            EntityHistoryInput(
                org=ORG, namespace=NS, entity=BILLING, limit=1, cursor=first.next_cursor
            )
        )
        assert not answered_unverified()
        assert degradations.current() == []
    assert desk.reach_reads == 1
    assert [d.decision_id for d in second.address_decisions or []] == [_id(1)]
    assert second.address_suggestions is None
