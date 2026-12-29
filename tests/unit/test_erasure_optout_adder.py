"""A user erasure blanks the user as the admin who added people to a namespace's
attribution opt-out list (`namespaces.forget_optout_adder`): under each such namespace's
directory claim, under each of the user's spellings, the whole row carried
and every entry kept, a person's opt-out outliving the admin who recorded it. A list
that does not read fails the step once the rest is blanked, with a reason that counts
such lists and names no namespace, which the ledger keeps whole and a saga hands whole
to its failed checkpoint, its audit row and its answer; the server log names the
namespaces in one line."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.erasure.app import saga, saga_steps
from server.erasure.domain.failure_reason import (
    ABANDONED_REASON_PREFIX,
    LAST_REASON_SEP,
    shown_reason,
)
from server.erasure.store import mutations
from server.knowledge.domain.attribution_optout import decode, encode, entry_of
from tests.unit.test_erasure_census_tail import _run

ORG = "acme"
STEP = "namespaces.forget_optout_adder"
# A list a newer build wrote: this build reads no entry of it.
NEWER = '[{"v": 2}]'
AT = datetime(2026, 11, 3, tzinfo=UTC)
UPDATED = datetime(2026, 11, 4, 9, 0, 0)


def _listed(*adders: str) -> str:
    return encode(
        [entry_of(ORG, f"p{i}@example.com", actor=a, at=AT) for i, a in enumerate(adders)]
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    w: dict[str, Any] = {
        "lists": {
            "eng": _listed("human:Bob@acme.com", "human:alice@acme.com"),
            "ops": _listed("human:alice@acme.com"),
        },
        "claims": [],
        "writes": [],
        "kept": [],
    }

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["bob", "bob@acme.com"]

    async def lists(org: str) -> dict[str, str]:
        return dict(w["lists"])

    async def row(org: str, namespace: str) -> dict[str, Any]:
        assert w["claims"][-1] == namespace, "read under the namespace's claim"
        return {
            "namespace": namespace,
            "title": "kept",
            "updated_at": UPDATED,
            "attribution_opt_out": w["lists"][namespace],
        }

    @asynccontextmanager
    async def claim(org: str, namespace: str) -> Any:
        w["claims"].append(namespace)
        yield

    async def write(
        org: str, rows: list[dict[str, Any]], *, edit: Any, keep_date: bool = False
    ) -> list[dict[str, Any]]:
        w["writes"].append((rows, edit))
        w["kept"].append(keep_date)
        return rows

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.principal_steps, "opt_out_lists", lists)
    monkeypatch.setattr(saga_steps.principal_steps, "namespace_row", row)
    monkeypatch.setattr(saga_steps, "account_change", claim)
    monkeypatch.setattr(saga_steps.namespace_rows, "write", write)
    return w


async def test_the_users_entries_lose_their_adder_and_stay(world: dict[str, Any]) -> None:
    assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 1

    assert world["claims"] == ["eng"]  # a list the user added no one to is not touched
    [([row], edit)] = world["writes"]
    assert row["title"] == "kept" and row["updated_at"] > UPDATED
    entries = decode(row["attribution_opt_out"])
    assert [e.added_by for e in entries] == ["", "human:alice@acme.com"]
    assert [e.sha256 for e in entries] == [e.sha256 for e in decode(world["lists"]["eng"])], (
        "every person stays on the list"
    )
    # Under Postgres the edit rewrites the locked head the same way.
    held = {"namespace": "eng", "attribution_opt_out": world["lists"]["eng"]}
    assert edit(held)["attribution_opt_out"] == row["attribution_opt_out"]
    assert edit(None) is None


async def test_the_rewrite_keeps_the_date_of_the_rows_last_writer(world: dict[str, Any]) -> None:
    """Fails when the step's rewrite is sent as a writer's, which the Postgres head dates
    by the clock: the check after a Postgres failover reads a registry row's date as its
    last write by a writer."""
    await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    assert world["kept"] == [True]


async def test_a_replay_leaves_an_entry_added_after_the_erasure_completed(
    world: dict[str, Any],
) -> None:
    """A replay names the second its erasure completed in. An entry the user added in a
    later second is a new write and keeps its adder; one added in that second or before
    loses it. A saga names no completion and blanks every entry the user added."""
    completed = datetime(2026, 11, 5, 12, 0, 0, tzinfo=UTC)
    bob = "human:bob@acme.com"
    times = (AT, completed + timedelta(milliseconds=999), completed + timedelta(seconds=1))
    world["lists"] = {
        "eng": encode(
            [entry_of(ORG, f"p{i}@example.com", actor=bob, at=at) for i, at in enumerate(times)]
        )
    }

    with mutations.completed_scope(completed):
        assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 2
    [([row], edit)] = world["writes"]
    assert [e.added_by for e in decode(row["attribution_opt_out"])] == ["", "", bob]
    # Under Postgres the edit rewrites the locked head under the same bound.
    held = {"namespace": "eng", "attribution_opt_out": world["lists"]["eng"]}
    assert edit(held)["attribution_opt_out"] == row["attribution_opt_out"]

    world["lists"]["eng"] = row["attribution_opt_out"]
    with mutations.completed_scope(completed):
        assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 0
    assert len(world["writes"]) == 1  # a replay run again leaves the later entry again
    assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 1


async def test_a_second_run_finds_nothing(world: dict[str, Any]) -> None:
    await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")
    [([row], _)] = world["writes"]
    world["lists"]["eng"] = row["attribution_opt_out"]

    assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 0
    assert len(world["writes"]) == 1


async def test_a_list_this_build_does_not_read_stops_no_other(world: dict[str, Any]) -> None:
    world["lists"] = {"aaa": NEWER, **world["lists"]}

    with pytest.raises(BackendUnavailableError) as failed:
        await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    assert failed.value.message == (
        "1 attribution opt-out list did not read and may name the user; the server log names it"
    )
    [([row], _)] = world["writes"]
    assert row["namespace"] == "eng", "the list it reads is blanked before the step fails"


async def test_the_failed_step_s_reason_counts_the_unread_lists_and_reaches_its_reader_whole(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the reason of a step that failed on unread lists names a namespace:
    every reader of a user erasure reads the reason, an admin of the org from whom an
    org-wide read hides a namespace among them. Fails too when the ledger keeps the
    error's kind alone, or cuts the reason, alone or as an abandoned saga's last, or when
    no line of the server log names the namespaces the reason leaves out."""
    world["lists"] = {"aaa": NEWER, **world["lists"], "zzz": "not a list"}

    with (
        caplog.at_level(logging.WARNING, logger=saga_steps.log.name),
        mutations.saga_scope("e1"),
        pytest.raises(BackendUnavailableError) as raised,
    ):
        await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    failed = raised.value
    assert failed.message == (
        "2 attribution opt-out lists did not read and may name the user; "
        "the server log names as many of them as one line holds"
    )
    assert "'" not in failed.message  # no quoted name
    assert not [word for word in ("aaa", "zzz", ORG) if word in failed.message]
    step_failed = saga_steps.ErasureStepError(STEP, failed)
    reason = str(step_failed)
    assert reason == f"{STEP}: BACKEND_UNAVAILABLE: {failed.message}"
    abandoned = f"{ABANDONED_REASON_PREFIX}5) exceeded{LAST_REASON_SEP}{reason}"
    assert shown_reason(reason) == reason and shown_reason(abandoned) == abandoned
    assert len(abandoned) <= 512  # what a checkpoint keeps of a reason
    # A failure of the moment: one warning and no traceback, and the attempt counts.
    assert isinstance(failed, saga._TRANSIENT_FAILURES)
    assert not saga._gives_back_attempt(step_failed)
    assert [r.getMessage() for r in caplog.records if r.name == saga_steps.log.name] == [
        "erasure e1: in org 'acme' 2 attribution opt-out lists did not read: 'aaa', 'zzz'"
    ]


async def test_the_server_log_names_one_unread_list_in_one_line(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a step that failed on one unread list leaves no record of which: its
    reason names none, so the server log holds one warning with the erasure, the org,
    the count as the reason words it and the list's namespace, quoted, with no count of
    others after it."""
    world["lists"] = {"aaa": NEWER, **world["lists"]}

    with (
        caplog.at_level(logging.WARNING, logger=saga_steps.log.name),
        mutations.saga_scope("e1"),
        pytest.raises(BackendUnavailableError),
    ):
        await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    assert [r.getMessage() for r in caplog.records if r.name == saga_steps.log.name] == [
        "erasure e1: in org 'acme' 1 attribution opt-out list did not read: 'aaa'"
    ]


@pytest.mark.usefixtures("no_mirrors")
async def test_a_saga_hands_the_failed_step_s_reason_whole_to_its_checkpoint_audit_and_answer(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a saga whose step failed on an unread list hands on another reason
    than the step's name, the error's code and its text: the `failure_reason` it passes
    to the failed checkpoint, the `erasure.failed` audit row it emits and its answer
    hold it whole. The checkpoint and the audit writer are the harness's stand-ins, so
    the case writes no ledger row. Fails too when the step's one line does not name the
    saga that ran it."""
    world["lists"] = {"aaa": NEWER, **world["lists"]}

    async def steps(org: str, namespace: Any, *, completed: Any, row: Any, verify: Any) -> Any:
        async def forget() -> int:
            return await saga_steps._step_forget_optout_adder_by_user(org, "bob")

        return [await saga._do_step(step_name=STEP, step_fn=forget, completed=completed, row=row)]

    audits: list[dict[str, Any]] = []
    caplog.set_level(logging.WARNING, logger=saga_steps.log.name)
    out, calls, checkpoints = await _run(monkeypatch, saga=steps, audits=audits)

    reason = (
        f"{STEP}: BACKEND_UNAVAILABLE: 1 attribution opt-out list did not read and may name "
        "the user; the server log names it"
    )
    assert calls[-2:] == ["checkpoint:failed", "audit:erasure.failed"]
    assert checkpoints[-1]["failure_reason"] == reason
    assert checkpoints[-1]["steps_completed"] == []
    (failed,) = [a for a in audits if a["event_type"] == "erasure.failed"]
    assert failed["subject"]["error"] == reason
    assert (out.status, out.failure_reason) == ("failed", reason)
    assert [r.getMessage() for r in caplog.records if r.name == saga_steps.log.name] == [
        "erasure e1: in org 'o' 1 attribution opt-out list did not read: 'aaa'"
    ]


async def test_a_list_written_unread_before_its_claim_fails_the_step_too(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list the step read, and a newer build rewrote before the step held the
    namespace's claim, is left as it is with the step reporting done."""

    @asynccontextmanager
    async def claim(org: str, namespace: str) -> Any:
        world["claims"].append(namespace)
        world["lists"][namespace] = NEWER
        yield

    monkeypatch.setattr(saga_steps, "account_change", claim)

    with pytest.raises(BackendUnavailableError) as failed:
        await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    assert failed.value.message.startswith("1 attribution opt-out list did not read ")
    assert world["claims"] == ["eng"] and world["writes"] == []


def test_the_step_runs_after_the_collection_owner_step() -> None:
    names = [name for name, _ in saga_steps.USER_STEPS]
    assert names.index(STEP) > names.index("collections.forget_owner")
