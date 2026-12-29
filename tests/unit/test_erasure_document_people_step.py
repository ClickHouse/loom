"""A user erasure's rewrite of the user's name on other writers' documents
(`document_people.scrub`) and the document writes it meets: the step rewrites the names
in place, waits out the writes that held a rewritten address's claim, looks again, and
rewrites again until a read finds no name. The saga runs it after the external backends
and every delete but the removal from a `loom authority migrate` pre-copy, which follows
it, and before it records its held documents and counts."""

from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError
from server.erasure.app import saga, saga_steps
from server.erasure.app.saga_steps import ErasureStepError
from server.erasure.domain.step_claims import StepClaimBusy
from server.erasure.store import mutations
from server.erasure.store.steps_pg import ScrubbedHeads
from server.erasure.workers.recovery import RecoveryConfig
from server.knowledge.app.source_claims import SOURCE_CLAIM_S, claim_name
from tests.unit.clock_fake import ManualClock

ORG = "acme"
STEP = "document_people.scrub"  # stored in the ledger's `steps_completed`
COPY = "authority_copy.forget"  # the removal from a pre-copy, which follows the rewrite
A, B = ("docs", "kb://a.md"), ("team", "kb://b.md")
WAIT_S = SOURCE_CLAIM_S + saga_steps._CLAIM_MARGIN_S
# Every tag of saga e1's mutations, as a read of system.mutations matches it.
E1_COMMANDS = "%erasure:e1:%"
# The bytes of the longest list of names a line holds, as `quoted_name` bounds one name.
LISTED_BYTES = 2_046


def _command(reason: str = "", *, done: bool = False) -> dict[str, Any]:
    """A row of system.mutations: a command of the saga on loom.documents."""
    return {
        "mutation_id": "m7",
        "is_done": int(done),
        "parts_to_do": 0 if done else 1,
        "latest_fail_reason": reason,
    }


_CANNOT_APPLY = "Code: 53. DB::Exception: Type mismatch in IN or VALUES section. (TYPE_MISMATCH)"


class _Stores:
    """The stores the step reads and writes, scripted: what each read of ClickHouse and
    each rewrite of the Postgres heads finds, in order (past a list, nothing), and the
    claims live at each read of them. `log` holds what the step did, in order. A read
    answers the addresses the legal-hold filter in scope does not exclude, as its
    statement does.
    `commands` is what each read of system.mutations lists of the saga's commands on
    loom.documents, in order (past the list, none): a row read is logged as `command`.
    `finished` is a command of the saga that is done and was created in the second of
    those: a read of the commands in any state lists it in place of them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.found: list[list[tuple[str, str]]] = []
        self.heads: list[list[tuple[str, str]]] = []
        # Claim names live at each read of the claims, in order; past the list, none.
        self.live: list[set[str]] = []
        self.live_for_s = 0.0  # every claim asked for is live until this time
        self.rewrite_takes_s = 0.0  # how long each rewrite of ClickHouse's versions runs
        self.log: list[Any] = []
        self.tags: list[str] = []  # the tag a mutation submitted by each rewrite carries
        self.sequential: list[bool] = []  # whether each rewrite ran in the sequential scope
        self.filters: list[Any] = []  # the legal-hold filter at each read and rewrite
        self.bounds: list[datetime | None] = []  # the time bound of each rewrite, heads first
        self.claims_read_at: list[float] = []  # the clock at each read of the claims
        self.commands: list[dict[str, Any]] = []
        self.finished: dict[str, Any] | None = None
        self.command_reads: list[str] = []  # the tags each read of system.mutations asked for
        self.clock = ManualClock()
        steps = saga_steps
        stores = self

        class _Listed:
            """The ClickHouse the step's own reads reach: system.mutations alone."""

            async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
                assert "FROM system.mutations" in sql and params["t"] == "documents"
                stores.command_reads.append(params["pat"])
                pending_only = "is_done = 0" in sql
                if stores.finished is not None and not pending_only:
                    return [stores.finished]
                if not stores.commands:
                    return []
                stores.log.append("command")
                row = stores.commands.pop(0)
                return [] if pending_only and row["is_done"] else [row]

        async def poll_sleep(seconds: float) -> None:  # a poll of a command waits no time
            self.clock.advance(seconds)

        async def nothing(org: str, user_id: str, *, rows_only: bool = False) -> int:
            return 0

        async def spellings(org: str, user_id: str) -> list[str]:
            return [user_id]

        async def pg_rewrite(
            org: str, names: list[str], *, before: datetime | None = None
        ) -> ScrubbedHeads:
            self.bounds.append(before)
            heads = self.heads.pop(0) if self.heads else []
            if heads:
                self.log.append("heads rewritten")
            return ScrubbedHeads(len(heads), heads)

        async def read(org: str, names: list[str]) -> list[tuple[str, str]]:
            self.log.append("read")
            held = mutations.current_doc_filter()
            self.filters.append(held)
            found = self.found.pop(0) if self.found else []
            return [a for a in found if held is None or a not in held.docs]

        async def rewrite(org: str, names: list[str], *, before: datetime | None = None) -> int:
            self.bounds.append(before)
            self.log.append("rewrite")
            self.filters.append(mutations.current_doc_filter())
            self.tags.append(mutations.mutation_tag("loom.documents", "UPDATE", "1", {}))
            self.sequential.append(sequential_reads_active())
            self.clock.advance(self.rewrite_takes_s)
            return 2

        async def any_live(names: list[str]) -> str | None:
            self.claims_read_at.append(self.clock.monotonic())
            live = self.live.pop(0) if self.live else set()
            if self.clock.monotonic() < self.live_for_s:
                live = live | set(names)
            held = sorted(live.intersection(names))
            self.log.append(("claims", list(names), bool(held)))
            return held[0] if held else None

        for name in ("erase_blobs_by_user", "delete_ingestions_by_user"):
            monkeypatch.setattr(steps.memory_steps, name, nothing)
        monkeypatch.setattr(steps.memory_steps, "delete_documents_by_user", nothing)
        monkeypatch.setattr(steps, "folded_spellings", spellings)
        monkeypatch.setattr(steps.pg_steps, "scrub_pg_document_people", pg_rewrite)
        monkeypatch.setattr(steps.living_steps, "documents_naming", read)
        monkeypatch.setattr(steps.living_steps, "scrub_document_people", rewrite)
        monkeypatch.setattr(steps.leases, "any_live", any_live)
        monkeypatch.setattr(steps.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr("server.core.ch.get_client", _Listed)
        monkeypatch.setattr(mutations.asyncio, "sleep", poll_sleep)

    async def run(self) -> int:
        return await saga_steps._step_scrub_document_people_by_user(
            ORG, "ana", sleep=self.clock.async_sleep
        )

    def did(self) -> list[str]:
        """The log with each read of the claims as `free` or `held`."""
        return [e if isinstance(e, str) else ("held" if e[2] else "free") for e in self.log]


def _claims(*addresses: tuple[str, str]) -> list[str]:
    return sorted(claim_name(ORG, ns, uri) for ns, uri in addresses)


async def test_a_user_no_document_names_costs_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an erasure of a user no document names rewrites, or reads a claim."""
    stores = _Stores(monkeypatch)
    assert await stores.run() == 0
    assert stores.log == ["read"] and stores.clock.sleeps == []


async def test_the_step_reads_rewrites_waits_and_reads_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step rewrites without looking again once the writes it met have
    ended, or reads the claims of other addresses than the ones it rewrote."""
    stores = _Stores(monkeypatch)
    stores.found = [[A, B]]
    assert await stores.run() == 2
    assert stores.log == ["read", "rewrite", ("claims", _claims(A, B), False), "read"]
    assert stores.clock.sleeps == []
    assert set(stores.bounds) == {None}  # a saga's rewrite takes every name


async def test_a_bound_rewrites_the_names_set_before_it_once_in_each_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step run with a time bound, as a replay of a completed erasure
    runs it, sends a rewrite of the Postgres heads or of ClickHouse's versions without
    the bound, or reads the names or a claim: a name set since the bound stays, so a
    read would find it at every pass and fail the step."""
    stores = _Stores(monkeypatch)
    stores.heads, stores.found = [[A]], [[A, B]] * (saga_steps._PEOPLE_PASSES + 1)
    bound = datetime(2026, 1, 2)
    step = saga_steps._step_scrub_document_people_by_user
    assert await step(ORG, "ana", sleep=stores.clock.async_sleep, before=bound) == 2
    assert stores.log == ["heads rewritten", "rewrite"] and stores.clock.sleeps == []
    assert stores.bounds == [bound, bound]
    assert stores.sequential == [True]  # the count that gates the mutation reads every write


async def test_a_live_claim_of_a_rewritten_address_delays_the_next_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step looks again while a write that held a rewritten address's
    claim at the rewrite still runs: that write may store the name after the look."""
    stores = _Stores(monkeypatch)
    stores.found = [[A, B]]
    stores.live = [{claim_name(ORG, *A)}, {claim_name(ORG, *A)}]
    assert await stores.run() == 2
    assert stores.did() == ["read", "rewrite", "held", "held", "free", "read"]
    assert stores.clock.sleeps == [1.0, 1.0]


async def test_a_claim_live_past_its_ttl_is_not_waited_for_and_fails_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a claim still live once the claim's TTL and the margin have passed
    since the rewrite ended keeps the step waiting, or fails it: that claim was taken
    after the rewrite (a claim is never renewed), by a write that reads the row under
    it, and an address that is written all the time always has one. Fails too when the
    wait is counted from before the rewrite: a write that took its claim while the
    rewrite ran may hold it for the claim's TTL after the rewrite ended."""
    stores = _Stores(monkeypatch)
    stores.found = [[A]]
    stores.rewrite_takes_s = 2 * WAIT_S  # a mutation that outlasts the wait
    stores.live_for_s = 10 * WAIT_S
    assert await stores.run() == 2
    did = stores.did()
    assert did[:2] == ["read", "rewrite"] and did[-1] == "read"
    assert set(did[2:-1]) == {"held"}
    # The last read of the claims is the first one past the wait after the rewrite.
    ended = stores.rewrite_takes_s
    assert ended + WAIT_S < stores.claims_read_at[-1] <= ended + WAIT_S + 1.0


def test_recoverys_stale_threshold_is_longer_than_a_source_claim_lives() -> None:
    """Fails when recovery's stale threshold is no longer than a claim's TTL and the
    margin: recovery would then resume a step that failed on a name while a write may
    still hold its claim, one the failed run's last rewrite of the Postgres heads met
    with no wait after it. The threshold counts from the saga's last checkpoint, which
    that failure writes. A run that stops during a rewrite or the wait after it writes
    none, so the threshold does not bound its resume, and a resumed run that finds no
    name does not wait."""
    assert RecoveryConfig().stale_threshold_seconds > WAIT_S


async def test_the_rewrite_reads_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite runs outside the sequential scope: its count gates the
    mutation, and one read from a replica that lags finds none of the versions the
    address read found, so no mutation is sent and the next read finds the name again."""
    stores = _Stores(monkeypatch)
    stores.found = [[A], [A]]
    assert await stores.run() == 4
    assert stores.sequential == [True, True]
    assert not sequential_reads_active()


async def test_a_name_found_by_the_second_read_is_rewritten_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step completes on a name a write in flight stored after the first
    rewrite: the second read finds it, and only a read that finds none ends the step."""
    stores = _Stores(monkeypatch)
    stores.found = [[A, B], [B]]
    assert await stores.run() == 4
    assert stores.log == [
        "read",
        "rewrite",
        ("claims", _claims(A, B), False),
        "read",
        "rewrite",
        ("claims", _claims(B), False),
        "read",
    ]


async def test_each_rewrite_of_a_run_tags_its_own_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a later rewrite of one run carries the tag of the first: the wait for
    a mutation reads the newest command with its tag, and one created in the same second
    as the finished first would end the wait before the rewrite did. Fails too when a
    rewrite carries the step's own tag, which the same rewrite of every run would
    share."""
    stores = _Stores(monkeypatch)
    stores.found = [[A], [A], [A]]
    with mutations.saga_scope("e1"), mutations.step_scope(STEP):
        own = mutations.mutation_tag("loom.documents", "UPDATE", "1", {})
        assert await stores.run() == 6
        assert mutations.current_saga() == ("e1", STEP)
    assert own not in stores.tags and len(set(stores.tags)) == 3


async def test_no_rewrite_of_a_repeated_run_carries_a_tag_of_the_run_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rewrite of a run the saga repeats carries the tag of a rewrite of the
    run before: that run's command is finished, the wait for a mutation reads the newest
    command listed with its tag, and a store that lists the new command a moment after
    it took it would end the wait on the finished one, before the rewrite did."""
    stores = _Stores(monkeypatch)
    passes = saga_steps._PEOPLE_PASSES
    stores.found = [[A]] * (passes + 1) + [[A]]
    with mutations.saga_scope("e1"), mutations.step_scope(STEP):
        with pytest.raises(StepClaimBusy):
            await stores.run()
        before = list(stores.tags)
        assert await stores.run() == 2
    again = stores.tags[len(before) :]
    assert len(before) == passes and len(again) == 1
    assert not set(before) & set(again)


async def test_a_repeated_run_fails_on_the_rewrite_that_keeps_failing_and_sends_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run the saga repeats sends a rewrite behind the one a run before it
    left pending: no run finds another's command by its own tag, and the wait for a
    mutation fails on the reason of the command that carries its tag alone, so the run
    would wait on its own command, queued behind the failing one, and every run would
    queue one more. The run waits on the pending command, found by the saga's tags, and
    fails with its reason at the third poll that reports one."""
    stores = _Stores(monkeypatch)
    stores.found = [[A]]
    stores.commands = [_command(_CANNOT_APPLY)] * 5
    with (
        mutations.saga_scope("e1"),
        mutations.step_scope(STEP),
        pytest.raises(mutations.MutationFailed, match="TYPE_MISMATCH"),
    ):
        await stores.run()
    # Three polls of the pending commands: the first is the look that finds one.
    assert stores.log == ["read"] + ["command"] * 3
    assert stores.tags == [] and stores.command_reads == [E1_COMMANDS] * 3


async def test_a_finished_command_of_the_same_second_does_not_end_the_wait_on_a_pending_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the wait on the saga's pending command reads the saga's newest command
    in any state: the commands the step sent on the table before its rewrite carry the
    saga's tags too, system.mutations times a command to the second, and a finished one
    of the pending command's second, read first, would end the wait, so the run would
    send its rewrite behind the failing one."""
    stores = _Stores(monkeypatch)
    stores.found = [[A]]
    stores.commands = [_command(_CANNOT_APPLY)] * 5
    stores.finished = _command(done=True)
    with (
        mutations.saga_scope("e1"),
        mutations.step_scope(STEP),
        pytest.raises(mutations.MutationFailed, match="TYPE_MISMATCH"),
    ):
        await stores.run()
    assert stores.tags == []


async def test_a_repeated_run_waits_for_a_pending_rewrite_before_it_sends_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run the saga repeats rewrites while the rewrite of a run before it is
    still pending, a second command over the same rows, or does not go on once that
    command is done: the names a write stored since are this run's to rewrite."""
    stores = _Stores(monkeypatch)
    stores.found = [[A]]
    stores.commands = [_command(), _command(), _command(done=True)]
    with mutations.saga_scope("e1"), mutations.step_scope(STEP):
        assert await stores.run() == 2
    assert stores.did() == ["read", "command", "command", "command", "rewrite", "free", "read"]
    assert stores.command_reads == [E1_COMMANDS] * 3


async def test_a_run_looks_for_a_pending_command_once_and_only_when_it_rewrites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run reads system.mutations for a user no document names, before a
    rewrite after its first (the run waited on each of its own), or outside a saga,
    where no tag ties a command to a run before."""
    stores = _Stores(monkeypatch)
    with mutations.saga_scope("e1"):
        assert await stores.run() == 0
        assert stores.command_reads == []
        stores.found = [[A], [A], [A]]
        assert await stores.run() == 6
        assert stores.command_reads == [E1_COMMANDS]
    stores.found = [[A]]
    assert await stores.run() == 2
    assert stores.command_reads == [E1_COMMANDS]


async def test_a_name_still_found_after_the_last_rewrite_fails_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step completes with a name it found left in place, or rewrites
    without bound: after its last rewrite a name still found fails it, as a busy claim
    no erasure holds, so the saga counts the attempt and runs the step again."""
    stores = _Stores(monkeypatch)
    passes = saga_steps._PEOPLE_PASSES
    stores.found = [[A]] * (passes + 1)
    with mutations.saga_scope("e1"), pytest.raises(StepClaimBusy) as busy:
        await stores.run()
    assert stores.did() == ["read", "rewrite", "free"] * passes + ["read"]
    assert isinstance(busy.value, BackendUnavailableError)  # transient: one warning line
    assert (busy.value.by_erasure, busy.value.same_saga) == (False, False)
    failed = ErasureStepError(STEP, busy.value)
    assert not saga._gives_back_attempt(failed) and not saga._held_by_another_run(failed)
    assert "acme" not in str(busy.value) and "ana" not in str(busy.value)


async def _line_of_a_failed_run(stores: _Stores, caplog: pytest.LogCaptureFixture) -> str:
    """The one line the step logs when it fails as a step of the erasure `e1`."""
    with (
        caplog.at_level(logging.WARNING, logger=saga_steps.log.name),
        mutations.saga_scope("e1"),
        pytest.raises(StepClaimBusy),
    ):
        await stores.run()
    [line] = [r.getMessage() for r in caplog.records if r.name == saga_steps.log.name]
    return line


async def test_a_step_that_fails_on_a_name_logs_how_many_addresses_and_their_namespaces(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a step that still finds a name after its last rewrite leaves no record
    of where: the ledger's reason names no scope, so the server log holds one warning
    with the erasure, the count of addresses and their namespaces, each once. Fails too
    when that line holds a document's address or a spelling of the user."""
    stores = _Stores(monkeypatch)
    again = ("docs", "kb://c.md")
    stores.found = [[A]] * saga_steps._PEOPLE_PASSES + [[A, B, again]]
    assert await _line_of_a_failed_run(stores, caplog) == (
        "erasure e1: 3 document addresses still name the user after 3 rewrites, "
        "in 'acme/docs', 'acme/team'"
    )


async def test_the_line_names_the_leading_namespaces_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the line of a step that still finds a name grows with the namespaces
    that hold one: it names the leading ones, each whole, within the bound on listed
    names, and says how many more there are."""
    stores = _Stores(monkeypatch)
    spread = [(f"team-{i:03d}", "kb://a.md") for i in range(300)]
    stores.found = [[A]] * saga_steps._PEOPLE_PASSES + [spread]
    line = await _line_of_a_failed_run(stores, caplog)
    head, _, listed = line.partition(" rewrites, in ")
    assert head == "erasure e1: 300 document addresses still name the user after 3"
    names, _, more = listed.rpartition(" and ")
    shown = names.split(", ")
    assert shown == [f"'acme/team-{i:03d}'" for i in range(len(shown))]
    assert more == f"{300 - len(shown)} more"
    following = f"'acme/team-{len(shown):03d}'"
    assert len(names.encode()) <= LISTED_BYTES < len(f"{names}, {following}".encode())


async def test_the_line_counts_one_namespace_past_the_bound_as_one_more(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the line of a step whose namespaces are one more than it lists ends
    in another count than ` and 1 more`, the words the other erasure step lines end a
    cut list with, or names the namespace it counts."""
    stores = _Stores(monkeypatch)
    # 120 names of 15 bytes with the 2 between them are 2,038 bytes: one more is past.
    spread = [(f"team-{i:03d}", "kb://a.md") for i in range(121)]
    assert len(", ".join(f"'acme/{ns}'" for ns, _ in spread[:120]).encode()) == 2_038
    stores.found = [[A]] * saga_steps._PEOPLE_PASSES + [spread]
    line = await _line_of_a_failed_run(stores, caplog)
    assert line.startswith("erasure e1: 121 document addresses still name the user after 3 ")
    assert line.endswith(", 'acme/team-118', 'acme/team-119' and 1 more")
    assert "team-120" not in line


async def test_each_page_of_claims_is_done_at_its_own_free_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the wait needs one read that finds every page of claims free together:
    with a claim live in one page at each read, never the same page twice running, it
    would last the whole TTL. A page is done at the first read that finds it free."""
    stores = _Stores(monkeypatch)
    # Two addresses whose claim names fill a parameter each: two pages.
    long_a, long_b = ("docs", "kb://a/" + "a" * 40_000), ("docs", "kb://b/" + "b" * 40_000)
    first, second = _claims(long_a, long_b)
    stores.found = [[long_a, long_b]]
    # Read by read: the first page held, the second free; then the first free.
    stores.live = [{first}, set(), set()]
    assert await stores.run() == 2
    assert stores.log == [
        "read",
        "rewrite",
        ("claims", [first], True),
        ("claims", [second], False),
        ("claims", [first], False),
        "read",
    ]
    assert stores.clock.sleeps == [1.0]


async def test_the_heads_postgres_rewrote_are_waited_for_and_looked_at_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, a head that named the user and has no
    ClickHouse version yet (a row still owed) ends the step without a second look, or
    its claim is not among the ones waited for."""
    stores = _Stores(monkeypatch)
    stores.heads = [[B]]
    stores.found = [[A]]
    assert await stores.run() == 2
    assert stores.log == [
        "heads rewritten",
        "read",
        "rewrite",
        ("claims", _claims(A, B), False),
        "read",
    ]

    again = _Stores(monkeypatch)
    again.heads = [[B]]
    assert await again.run() == 2
    assert again.log == [
        "heads rewritten",
        "read",
        "rewrite",
        ("claims", _claims(B), False),
        "read",
    ]


async def test_under_postgres_a_claim_it_cannot_store_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the wait asks Postgres for a claim name it cannot store (a NUL in an
    address ClickHouse holds): the lease read refuses it, and the step would fail on a
    claim no write can hold there."""
    from server.core import pg

    stores = _Stores(monkeypatch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    stores.found = [[A, ("docs", "kb://nul\x00.md")]]
    assert await stores.run() == 2
    assert stores.log == ["read", "rewrite", ("claims", _claims(A), False), "read"]


async def test_the_documents_step_of_a_user_rewrites_no_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `documents.tombstone` of a user erasure reads or rewrites the names on
    other writers' documents: the step deletes the user's originals, ingestion rows and
    documents, and the rewrite is `document_people.scrub` alone."""
    stores = _Stores(monkeypatch)
    stores.found = [[A]]
    assert await saga_steps._step_delete_documents_by_user(ORG, "ana") == 0
    assert stores.log == []
    assert saga_steps.DOCUMENT_PEOPLE_STEP == STEP


def _saga_over(monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> list[str]:
    """A user saga whose two document steps of this file run for real over `_Stores`
    and whose other steps are recorded and checkpointed without running, with two
    external backends and no legal hold. The step names, in the order the saga ran them."""
    from server.core import pg

    ran: list[str] = []
    real = saga._do_step

    async def nothing(*a: Any, **kw: Any) -> int:
        return 0

    async def no_holds(*a: Any, **kw: Any) -> tuple[list[str], dict[str, str]]:
        return [], {}

    async def do_step(*, step_name: str, completed: set[str], **kw: Any) -> Any:
        ran.append(step_name)
        if step_name in ("documents.tombstone", STEP):
            return await real(step_name=step_name, completed=completed, **kw)
        completed.add(step_name)
        return SimpleNamespace(step=step_name, rows_affected=0, notes="")

    backends = [
        SimpleNamespace(name=name, delete_user_id=nothing) for name in ("langfuse", "clickstack")
    ]
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(saga, "_do_step", do_step)
    monkeypatch.setattr(saga, "_checkpoint_running", nothing)
    monkeypatch.setattr(saga.erasure_backends, "all_backends", lambda: backends)
    monkeypatch.setattr(saga_steps.held_steps, "scope_holders", no_holds)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", nothing)
    monkeypatch.setattr(saga, "pin_person_hashes", nothing)  # no directory to read
    return ran


@pytest.mark.parametrize("postgres", [False, True])
async def test_a_name_that_stays_fails_the_saga_after_every_step_but_a_pre_copys_removal_and_every_backend(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a name still found after the last rewrite stops a user erasure with an
    external backend's step not run, or another Loom step but the removal from a
    pre-copy, which follows the rewrite because the copy finds a head by the name, or
    when that removal, the record of held documents or the census runs after it: the
    rewrite fails while a name is still stored, so only the steps that must follow it
    stand behind it."""
    stores = _Stores(monkeypatch)
    stores.found = [[A]] * (saga_steps._PEOPLE_PASSES + 1)
    ran = _saga_over(monkeypatch, postgres=postgres)
    completed: set[str] = set()
    with mutations.saga_scope("e1"), pytest.raises(ErasureStepError) as failed:
        await saga._saga_user_id("o", "alice", completed=completed, row={})
    assert failed.value.step == STEP and isinstance(failed.value.cause, StepClaimBusy)
    assert str(failed.value).startswith(f"{STEP}: BACKEND_UNAVAILABLE: documents still name")
    assert not saga._gives_back_attempt(failed.value)  # the attempt counts
    names = [n for n, _ in saga_steps.authority_steps(saga_steps.USER_STEPS)]
    others = [n for n in names if n not in (STEP, COPY)]
    assert ("pg_knowledge.delete" in others) == postgres
    assert (COPY in names) != postgres  # a ClickHouse-authority saga's step alone
    assert ran == [*others, "langfuse.delete_user", "clickstack.delete_user", STEP]
    assert completed == set(ran[:-1])  # every step that ran but the rewrite
    principal = {
        "grants.revoke",
        "groups.remove_member",
        "personal.retire",
        "collections.forget_owner",
    }
    assert principal <= completed and "documents.tombstone" in completed


@pytest.mark.parametrize("postgres", [False, True])
async def test_with_no_name_left_the_rewrite_runs_between_the_backends_and_the_record(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the saga runs the rewrite anywhere but right after the last backend's
    step, when anything but the removal from a pre-copy stands between it and the record
    of held documents, or when a run that finds no name reads the names more than once or
    waits for a write."""
    stores = _Stores(monkeypatch)
    ran = _saga_over(monkeypatch, postgres=postgres)
    await saga._saga_user_id("o", "alice", completed=set(), row={})
    copy = [] if postgres else [COPY]
    at = ran.index(STEP)
    assert ran[at - 1 : at + 2 + len(copy)] == [
        "clickstack.delete_user",
        STEP,
        *copy,
        "erasure_hold_waits.record",
    ]
    assert stores.log == ["read"] and stores.clock.sleeps == []


async def test_a_user_saga_over_steps_without_the_name_rewrite_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user saga whose steps lack the name rewrite runs a step before it
    fails, or fails without naming the step it lacks."""
    ran = _saga_over(monkeypatch, postgres=False)

    async def other(org: str, user_id: str) -> int:
        return 0

    monkeypatch.setattr(saga, "USER_STEPS", (("memory.tombstone", other),))
    with pytest.raises(KeyError, match=STEP):
        await saga._saga_user_id(ORG, "alice", completed=set(), row={})
    assert ran == []


async def test_the_saga_rewrites_no_name_on_a_document_a_legal_hold_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the saga runs the rewrite outside a user erasure's legal-hold filter:
    with a hold on one namespace, each read of the names and the rewrite carry the
    filter that leaves that namespace's held document out, so its name stays and no
    write to it is waited for, while the other document's name is rewritten."""
    from server.erasure.domain.held_scope import HeldScope

    stores = _Stores(monkeypatch)
    stores.found = [[A, B]]
    ran = _saga_over(monkeypatch, postgres=False)
    held = HeldScope(namespaces=(B[0],), docs=((*B, ""),), doc_keys=(7,))

    async def scope_holders(*a: Any, **kw: Any) -> tuple[list[str], dict[str, str]]:
        return [B[0]], {}

    async def held_scope(*a: Any, **kw: Any) -> HeldScope:
        return held

    monkeypatch.setattr(saga_steps.held_steps, "scope_holders", scope_holders)
    monkeypatch.setattr(saga_steps.held_steps, "held_scope", held_scope)
    await saga._saga_user_id(ORG, "alice", completed=set(), row={})
    assert STEP in ran
    assert stores.log == ["read", "rewrite", ("claims", _claims(A), False), "read"]
    (skipped,) = set(stores.filters)  # one filter, at both reads and at the rewrite
    assert (skipped.mode, skipped.docs, skipped.namespaces) == ("exclude", (B,), (B[0],))
