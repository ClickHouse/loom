"""The notices beside a setting (`setting_notices`): the warning a change of
`audit_reads_required` answers on two self-hosted replicas, and the notices that hold for
a value in force, whoever set it."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import replica_shape
from server.core.replica_shape import ReplicaShape
from server.insights.app import setting_gates, setting_notices
from server.settings import AUDIT_READS_REQUIRED_SETTING, settings

REQUIRED = AUDIT_READS_REQUIRED_SETTING


def _layout(monkeypatch: pytest.MonkeyPatch, shape: ReplicaShape | Exception) -> list[int]:
    """The layout each read answers; the reads, counted."""
    reads: list[int] = []

    async def read(_ch: Any) -> ReplicaShape:
        reads.append(1)
        if isinstance(shape, Exception):
            raise shape
        return shape

    monkeypatch.setattr(replica_shape, "read_shape", read)
    return reads


def _fleet(monkeypatch: pytest.MonkeyPatch, at: bool) -> list[int]:
    reads: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        reads.append(migration)
        return at

    monkeypatch.setattr(setting_notices.machines, "fleet_at", fleet_at)
    return reads


def _row(value: str, source: str = "default") -> dict[str, Any]:
    return {"value": value, "source": source}


@pytest.mark.asyncio
async def test_requiring_receipts_on_two_self_hosted_replicas_warns_with_the_undo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the change that makes one replica's loss refuse every covered read says
    nothing, its warning carries no value to go back to, or it does not say how many
    replicas are active."""
    _layout(monkeypatch, ReplicaShape("two_replica_self_hosted", 2, 2))
    [warning] = await setting_notices.advise(
        REQUIRED, before=_row("off"), after=_row("bots", "override"), ch=object()
    )
    assert warning["code"] == "receipts_refused_while_replica_down"
    assert (warning["setting"], warning["previous"], warning["previous_source"]) == (
        REQUIRED,
        "off",
        "default",
    )
    assert warning["text"].startswith(
        f"{REQUIRED}=bots on a two-replica self-hosted ClickHouse (2 of 2 replicas active now)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape",
    [
        ReplicaShape("single_server"),
        ReplicaShape("quorum_replicas", 3, 3),
        ReplicaShape("shared_storage", 2, 2),
        ReplicaShape("unknown"),
    ],
)
async def test_any_other_layout_answers_no_warning(
    shape: ReplicaShape, monkeypatch: pytest.MonkeyPatch
) -> None:
    _layout(monkeypatch, shape)
    assert (
        await setting_notices.advise(
            REQUIRED, before=_row("off"), after=_row("all", "override"), ch=object()
        )
        == []
    )


@pytest.mark.asyncio
async def test_a_layout_that_cannot_be_read_says_so_and_never_fails_the_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _layout(monkeypatch, RuntimeError("system.replicas unreadable"))
    [warning] = await setting_notices.advise(
        REQUIRED, before=_row("off"), after=_row("bots", "override"), ch=object()
    )
    assert (warning["code"], warning["previous"]) == ("advice_unavailable", "off")
    assert "could not be read" in warning["text"]


@pytest.mark.asyncio
async def test_turning_it_off_or_another_setting_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _layout(monkeypatch, ReplicaShape("two_replica_self_hosted", 2, 2))
    assert (
        await setting_notices.advise(
            REQUIRED, before=_row("bots", "override"), after=_row("off"), ch=object()
        )
        == []
    )
    assert (
        await setting_notices.advise(
            "http_client_timeout_s", before=_row("30"), after=_row("60"), ch=object()
        )
        == []
    )
    assert await setting_notices.advise(REQUIRED, before=None, after=None, ch=object()) == []
    assert reads == []


@pytest.mark.asyncio
async def test_a_value_in_force_carries_its_notices_whoever_set_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a value set in the environment, which no change answered, shows no
    notice, or a notice is shown, or anything read, for a value that is not in force."""
    _layout(monkeypatch, ReplicaShape("two_replica_self_hosted", 2, 1))
    fleet = _fleet(monkeypatch, at=False)
    values = {REQUIRED: "bots"}
    notices = await setting_notices.standing(object(), in_force=values.__getitem__)
    assert [(n["code"], n["setting"]) for n in notices] == [
        ("fleet_not_ready", REQUIRED),
        ("receipts_refused_while_replica_down", REQUIRED),
    ]
    assert all(n["text"] and "previous_source" not in n for n in notices)
    assert "(1 of 2 replicas active now)" in notices[1]["text"]
    assert fleet == [setting_gates.FLEET_GATED[REQUIRED].migration()]

    _fleet(monkeypatch, at=True)
    notices = await setting_notices.standing(object(), in_force=values.__getitem__)
    assert [n["code"] for n in notices] == ["receipts_refused_while_replica_down"]

    values[REQUIRED] = "off"
    reads = _layout(monkeypatch, ReplicaShape("two_replica_self_hosted", 2, 1))
    fleet = _fleet(monkeypatch, at=False)
    assert await setting_notices.standing(object(), in_force=values.__getitem__) == []
    assert reads == [] and fleet == []


@pytest.mark.asyncio
async def test_by_default_the_values_are_this_processs(monkeypatch: pytest.MonkeyPatch) -> None:
    _layout(monkeypatch, ReplicaShape("two_replica_self_hosted", 2, 2))
    _fleet(monkeypatch, at=True)
    monkeypatch.setattr(settings, "audit_reads_required", "all")
    [notice] = await setting_notices.standing(object())
    assert notice["text"].startswith(f"{REQUIRED}=all ")


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["raises", "slow"])
async def test_notices_the_list_cannot_read_in_time_say_so(
    monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    """Fails when Deployment settings shows a value in force with no notice because the
    reads behind its notices raised or ran past their bound, shows one for "off", or
    blames the replica layout alone when the fleet's read may be the one that failed."""
    import asyncio

    async def standing(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        if cut == "raises":
            raise RuntimeError("heartbeats unread")
        await asyncio.sleep(10)
        return []

    monkeypatch.setattr(setting_notices, "standing", standing)
    monkeypatch.setattr(settings, "audit_reads_required", "bots")
    [notice] = await setting_notices.standing_within(0.01)
    assert (notice["code"], notice["setting"]) == ("advice_unavailable", REQUIRED)
    assert notice["text"] == setting_notices.NOTICES_UNREAD_TEXT.format(
        setting=REQUIRED, value="bots"
    )
    assert "every live process runs the release" in notice["text"]
    assert "one replica's loss" in notice["text"]
    monkeypatch.setattr(settings, "audit_reads_required", "off")
    assert await setting_notices.standing_within(0.01) == []


@pytest.mark.asyncio
async def test_notices_read_in_time_are_the_standing_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    _layout(monkeypatch, ReplicaShape("two_replica_self_hosted", 2, 2))
    _fleet(monkeypatch, at=True)
    monkeypatch.setattr(settings, "audit_reads_required", "all")
    monkeypatch.setattr(setting_notices, "get_client", object)
    [notice] = await setting_notices.standing_within(5.0)
    assert notice["code"] == "receipts_refused_while_replica_down"
