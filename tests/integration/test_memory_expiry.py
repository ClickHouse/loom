"""on_expire end to end: set with a 1 s TTL and each
post-action, let it expire, run memory.sweep_expired, and read back."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

ORG = unique_org("expire")


def _post(client: httpx.Client, op: str, body: dict) -> httpx.Response:
    return client.post(f"/v1/{op}", json=body)


@pytest.fixture
def ns() -> str:
    return f"ex-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def admin(control_plane_url: str, mint_test_token):
    tok = mint_test_token(org=ORG, namespaces=["*"], roles=["admin"], subject="a1")
    with httpx.Client(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {tok}"}, timeout=30.0
    ) as c:
        yield c


def _ident(ns: str, **extra) -> dict:
    return {"org": ORG, "namespace": ns, "agent": "t", **extra}


def _set(c: httpx.Client, ns: str, key: str, value: str, **extra) -> dict:
    r = _post(
        c,
        "memory.set",
        _ident(ns, memory_key=key, value=value, memory_type="semantic", classify=False, **extra),
    )
    assert r.status_code == 200, r.text
    return r.json()


def _wait_hidden(c: httpx.Client, ns: str, key: str) -> None:
    wait_until(
        lambda: not _post(c, "memory.get", _ident(ns, memory_key=key)).json()["found"],
        max_wait=15,
        interval=0.2,
        description=f"{key} to expire",
    )


@pytest.mark.parametrize("days", [1, 30])
def test_capture_keeps_the_table_window_in_both_orders(
    admin: httpx.Client, ns: str, days: int
) -> None:
    def capture(tool: str, schedule: bool = True) -> dict:
        data = _ident(ns, tool_name=tool, demote_after_capture=schedule)
        r = _post(admin, "observe.record", data)
        assert r.status_code == 200, r.text
        saved = r.json()
        assert (saved["capture_demote_days"] is not None) is schedule
        return _ident(ns, memory_key=saved["memory_key"])

    early = capture("Read")
    r = _post(
        admin,
        "namespace.register",
        {"org": ORG, "namespace": ns, "owner_email": "", "retention_days": days},
    )
    assert r.status_code == 200, r.text
    rule = _post(admin, "namespace.get", {"org": ORG, "namespace": ns}).json()
    assert rule["retention_days"] == days
    for key in (early, capture("Bash"), capture("Edit", False)):
        row = _post(admin, "memory.get", key).json()
        # The table's coalesce(expires_at, created_at + N) must use its window
        # whether it is shorter or longer than the confidence timer.
        assert row["found"] and row["expires_at"] is None and not row["on_expire"]


def test_a_repeated_capture_and_a_recreated_key_can_share_a_batch(
    admin: httpx.Client, ns: str
) -> None:
    _set(admin, ns, "old", "Old note.", labels=[])
    removed = _post(admin, "memory.delete", _ident(ns, memory_key="old"))
    assert removed.status_code == 200, removed.text
    assert not _post(admin, "memory.get", _ident(ns, memory_key="old")).json()["found"]
    saved = _post(admin, "observe.record", _ident(ns, tool_name="Read", demote_after_capture=True))
    assert saved.status_code == 200 and saved.json()["capture_demote_days"] is not None, saved.text
    key = saved.json()["memory_key"]
    prior = _post(admin, "memory.get", _ident(ns, memory_key=key)).json()
    entries = [
        {
            "memory_key": key,
            "memory_type": "episodic",
            "value": prior["value"],
            "derived_from": [f"memory:{ns}/{key}"],
            "sensitivity": "low",
        },
        {"memory_key": "old", "memory_type": "episodic", "value": "Fresh note.", "labels": []},
    ]
    reply = _post(admin, "memory.bulk_set", _ident(ns, entries=entries))
    assert reply.status_code == 200, reply.text
    new = _post(admin, "memory.get", _ident(ns, memory_key=key)).json()
    assert new["version"] != prior["version"]
    assert _post(admin, "memory.get", _ident(ns, memory_key="old")).json()["value"] == "Fresh note."


@pytest.mark.slow
def test_a_far_future_timer_leaves_the_only_slot_for_a_due_row(
    admin: httpx.Client, ns: str, ch_client: Any
) -> None:
    from tests.integration._spawn import loom_server

    # This timer falls beyond the range of ClickHouse DateTime.
    env = {"LOOM_MEMORY_RUN_COMPLETE_EXPIRE_DAYS": "36500", "LOOM_BACKGROUND_WORKERS": "off"}
    with (
        loom_server("long-observation", env) as base,
        httpx.Client(base_url=base, headers=admin.headers, timeout=30.0) as client,
    ):
        saved = _post(
            client, "observe.record", _ident(ns, tool_name="Read", demote_after_capture=True)
        )
        assert saved.status_code == 200 and saved.json()["capture_demote_days"] == 36500, saved.text
        _set(client, ns, "temporary", "Short note", ttl_seconds=1)
        _wait_hidden(client, ns, "temporary")
        # A Postgres read can hide the note before the sweep's ClickHouse scan
        # sees it. Both timers must be present for the one-slot check.
        key = saved.json()["memory_key"]

        def timers_visible() -> bool:
            rows = ch_client.query(
                "SELECT countIf(memory_key = 'temporary' AND expires_at <= now()), "
                "countIf(memory_key = {key:String} AND capture_demote_days = 36500) "
                "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
                "AND tombstoned_at IS NULL",
                parameters={"org": ORG, "ns": ns, "key": key},
            ).result_rows
            return rows == [(1, 1)]

        wait_until(timers_visible, description="both timers visible to the expiry scan")
        body = {"org": ORG, "namespace": ns, "limit": 1}
        result = _post(client, "memory.sweep_expired", body)
        assert result.status_code == 200 and result.json()["tombstoned"] == 1, result.text
        assert _post(client, "memory.sweep_expired", body).json()["scanned"] == 0
        assert _post(client, "memory.get", _ident(ns, memory_key=key)).json()["confidence"] == 1.0


@pytest.mark.slow
def test_each_post_action(admin: httpx.Client, ns: str) -> None:
    _set(admin, ns, "gone", "tombstone me", ttl_seconds=1)
    _set(admin, ns, "stale", "demote me", ttl_seconds=1, on_expire="demote", expire_reason="aging")
    _set(
        admin,
        ns,
        "secret",
        "anonymize me",
        ttl_seconds=1,
        on_expire="anonymize",
        expire_reason="retention",
    )
    keep = _set(admin, ns, "keep", "not expiring", on_expire="demote")
    got = _post(admin, "memory.get", _ident(ns, memory_key="keep")).json()
    assert got["on_expire"] == "demote" and got["expires_at"] is None
    # hidden from reads once the TTL passes, before any sweep
    for k in ("gone", "stale", "secret"):
        _wait_hidden(admin, ns, k)

    # update_by_id on an expired row is refused, then revived explicitly
    r = _post(
        admin,
        "memory.update_by_id",
        {"org": ORG, "memory_id": keep["memory_id"], "value": "still fine"},
    )
    assert r.status_code == 200  # not expired
    stale_id = _post(admin, "memory.history", _ident(ns, memory_key="stale")).json()
    # dry run first
    r = _post(admin, "memory.sweep_expired", {"org": ORG, "namespace": ns, "dry_run": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] and (d["tombstoned"], d["demoted"], d["anonymized"]) == (1, 1, 1)
    assert {s["memory_key"] for s in d["sample"]} == {"gone", "stale", "secret"}
    # still hidden, nothing written
    assert not _post(admin, "memory.get", _ident(ns, memory_key="stale")).json()["found"]

    r = _post(admin, "memory.sweep_expired", {"org": ORG, "namespace": ns})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["tombstoned"], d["demoted"], d["anonymized"], d["locked_skipped"]) == (1, 1, 1, 0)
    assert d["failures"] == []

    # tombstone: gone from get, restorable
    assert not _post(admin, "memory.get", _ident(ns, memory_key="gone")).json()["found"]
    r = _post(admin, "memory.restore", _ident(ns, memory_key="gone"))
    assert r.status_code == 200 and r.json()["restored"] is True

    # demote: back, no expiry, confidence halved, reason recorded
    got = _post(admin, "memory.get", _ident(ns, memory_key="stale")).json()
    assert got["found"] and got["expires_at"] is None and got["on_expire"] == ""
    assert abs(got["confidence"] - 0.5) < 1e-3
    assert got["expire_reason"].startswith("demoted on expiry: aging")

    # anonymize: shell row, marker value, no expiry
    got = _post(admin, "memory.get", _ident(ns, memory_key="secret")).json()
    assert got["found"] and got["value"] == "[EXPIRED]" and got["expires_at"] is None

    # a second pass finds nothing
    d = _post(admin, "memory.sweep_expired", {"org": ORG, "namespace": ns}).json()
    assert d["scanned"] == 0
    del stale_id


@pytest.mark.slow
def test_expired_update_is_refused_then_revived(admin: httpx.Client, ns: str) -> None:
    w = _set(admin, ns, "note", "v1", ttl_seconds=1, on_expire="demote")
    _wait_hidden(admin, ns, "note")
    r = _post(
        admin, "memory.update_by_id", {"org": ORG, "memory_id": w["memory_id"], "value": "v2"}
    )
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert d["code"] == "EXPIRED" and d["on_expire"] == "demote" and d["memory_key"] == "note"
    r = _post(
        admin,
        "memory.update_by_id",
        {"org": ORG, "memory_id": w["memory_id"], "value": "v2", "revive": True},
    )
    assert r.status_code == 200 and r.json()["updated"]
    got = _post(admin, "memory.get", _ident(ns, memory_key="note")).json()
    assert got["found"] and got["value"] == "v2" and got["expires_at"] is None


# Long enough for the copies of the source to be made before its expiry passes.
_COPY_TTL_S = 10


@pytest.mark.slow
def test_a_copy_ends_with_the_source_whose_expiry_removes_its_text(
    admin: httpx.Client, ns: str
) -> None:
    """Fails when a copy into another namespace keeps the text its source's `anonymize`
    expiry removes or carries an expiry that deletes its source, or when a copy by hand is
    made of a source past its expiry or of the shell the sweep leaves."""
    dst = f"{ns}-to"

    def held(key: str) -> dict[str, Any]:
        return _post(admin, "memory.get", {"org": ORG, "namespace": dst, "memory_key": key}).json()

    _set(admin, ns, "plain", "text with an end of its own", ttl_seconds=3600)
    src = _set(
        admin,
        ns,
        "secret",
        "text its writer wants removed",
        ttl_seconds=_COPY_TTL_S,
        on_expire="anonymize",
        expire_reason="retention",
    )
    source = _post(admin, "memory.get", _ident(ns, memory_key="secret")).json()
    hand = {"from_org": ORG, "from_namespace": ns, "to_namespace": dst}
    by_key = {**hand, "memory_key": "secret"}
    by_id = {**hand, "from_memory_id": src["memory_id"], "target_key": "secret-by-id"}
    copies = (
        ("memory.copy_to", by_key),
        ("memory.cross_promote", by_id),
        ("memory.copy_to", {**hand, "memory_key": "plain"}),
    )
    for op, body in copies:
        r = _post(admin, op, body)
        assert r.status_code == 200, r.text
    for key in ("secret", "secret-by-id"):
        copy = held(key)
        assert copy["found"], key
        carried = (copy["expires_at"], copy["on_expire"], copy["expire_reason"])
        assert carried == (source["expires_at"], "anonymize", "retention"), key
    # An expiry that deletes its source is that row's own.
    plain = held("plain")
    assert plain["found"] and (plain["expires_at"], plain["on_expire"]) == (None, "")

    # The source and its copies leave reads at the same time, before any sweep.
    wait_until(
        lambda: not _post(admin, "memory.get", _ident(ns, memory_key="secret")).json()["found"],
        max_wait=_COPY_TTL_S + 30,
        interval=0.2,
        description="the source to expire",
    )
    assert not held("secret")["found"] and not held("secret-by-id")["found"]
    # A source past its expiry is not found, and nothing is written.
    late = (
        ("memory.copy_to", {**by_key, "target_key": "late"}),
        ("memory.cross_promote", {**by_id, "target_key": "late"}),
    )
    for op, body in late:
        r = _post(admin, op, body)
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["code"] == "RESOURCE_NOT_FOUND", op

    for namespace, shells in ((ns, 1), (dst, 2)):
        r = _post(admin, "memory.sweep_expired", {"org": ORG, "namespace": namespace})
        assert r.status_code == 200, r.text
        d = r.json()
        assert (d["anonymized"], d["tombstoned"], d["failures"]) == (shells, 0, []), namespace
    rows = (_post(admin, "memory.get", _ident(ns, memory_key="secret")).json(), held("secret"))
    for got in (*rows, held("secret-by-id")):
        assert got["found"] and got["value"] == "[EXPIRED]" and got["expires_at"] is None

    # The shell holds no text to copy.
    for op, body in late:
        r = _post(admin, op, body)
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "redacted"), op
    assert not held("late")["found"]
    assert held("plain")["value"] == "text with an end of its own"
