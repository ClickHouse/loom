"""memory.apply end to end: filter target with dry run then
enforce, a locked row as a refused row, label add / remove, demote,
search target, truncation; the marks of pinned, verified and file-rule rows, their
totals, and the three predicates that leave such rows in or out; an enforcing call
raced by another client's writes."""

from __future__ import annotations

import asyncio
import time
import uuid

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

ORG = unique_org("apply")


def _post(client: httpx.Client, op: str, body: dict) -> httpx.Response:
    return client.post(f"/v1/{op}", json=body)


@pytest.fixture
def ns() -> str:
    return f"ap-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def writer(control_plane_url: str, mint_test_token):
    tok = mint_test_token(org=ORG, namespaces=["*"], roles=["writer"], subject="w1")
    with httpx.Client(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {tok}"}, timeout=30.0
    ) as c:
        yield c


def _ident(ns: str, **extra) -> dict:
    return {"org": ORG, "namespace": ns, "agent": "t", **extra}


def _set(c: httpx.Client, ns: str, key: str, value: str, tags: list[str]) -> dict:
    r = _post(
        c,
        "memory.set",
        _ident(ns, memory_key=key, value=value, memory_type="semantic", tags=tags, classify=False),
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_filter_dry_run_then_enforce_with_a_locked_row(writer: httpx.Client, ns: str) -> None:
    for i in range(4):
        _set(writer, ns, f"mig_{i}", f"q3 migration note {i}", ["q3-migration", "infra"])
    _set(writer, ns, "keep", "unrelated", ["other"])
    r = _post(
        writer, "memory.lock", _ident(ns, memory_key="mig_3", mode="no_delete", reason="audit")
    )
    assert r.status_code == 200 and r.json()["locked"]

    body = _ident(
        ns,
        target={"filter": {"tags_any": ["q3-migration"]}},
        action="delete",
        reason="migration closed",
        limit=10,
    )
    r = _post(writer, "memory.apply", body)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] and d["target"] == "filter" and d["matched"] == 4
    assert d["would_apply"] == 3 and d["refused"] == 1 and d["applied"] == 0 and not d["truncated"]
    refused = [x for x in d["rows"] if x["status"] == "refused"][0]
    assert refused["memory_key"] == "mig_3" and "locked no_delete" in refused["detail"]
    # nothing happened
    assert _post(writer, "memory.get", _ident(ns, memory_key="mig_0")).json()["found"]

    # limit smaller than the match → truncated
    r = _post(writer, "memory.apply", {**body, "limit": 2})
    assert r.status_code == 200 and r.json()["truncated"] is True and r.json()["matched"] == 2

    r = _post(writer, "memory.apply", {**body, "dry_run": False})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["applied"] == 3 and d["refused"] == 1
    for i in range(3):
        assert not _post(writer, "memory.get", _ident(ns, memory_key=f"mig_{i}")).json()["found"]
    assert _post(writer, "memory.get", _ident(ns, memory_key="mig_3")).json()["found"]
    assert _post(writer, "memory.get", _ident(ns, memory_key="keep")).json()["found"]


def test_label_demote_expire_and_search_targets(writer: httpx.Client, ns: str) -> None:
    _set(writer, ns, "rb_1", "runbook: rotate the CH password quarterly", ["runbook"])
    _set(writer, ns, "rb_2", "runbook: failover steps for the staging service", ["runbook"])
    _set(writer, ns, "note", "a note about lunch", ["misc"])

    r = _post(
        writer,
        "memory.apply",
        _ident(
            ns,
            target={"keys": ["rb_1", "rb_2", "nope"]},
            action="label",
            reason="tag runbooks",
            dry_run=False,
            label={"tags": ["ops", "runbook"], "mode": "add"},
        ),
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 2 and d["applied"] == 2
    got = _post(writer, "memory.get", _ident(ns, memory_key="rb_1")).json()
    assert sorted(got["tags"]) == ["ops", "runbook"]

    r = _post(
        writer,
        "memory.apply",
        _ident(
            ns,
            target={"keys": ["rb_1"]},
            action="label",
            reason="untag",
            dry_run=False,
            label={"tags": ["ops"], "mode": "remove"},
        ),
    )
    assert r.json()["applied"] == 1
    assert _post(writer, "memory.get", _ident(ns, memory_key="rb_1")).json()["tags"] == ["runbook"]

    r = _post(
        writer,
        "memory.apply",
        _ident(
            ns,
            target={"filter": {"tags_all": ["runbook"]}},
            action="demote",
            reason="aging",
            limit=10,
            dry_run=False,
            demote={"confidence_factor": 0.5},
        ),
    )
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == 2
    got = _post(writer, "memory.get", _ident(ns, memory_key="rb_2")).json()
    assert abs(got["confidence"] - 0.5) < 1e-3

    r = _post(
        writer,
        "memory.apply",
        _ident(
            ns,
            target={"keys": ["rb_2"]},
            action="expire",
            reason="review in a day",
            dry_run=False,
            expire={"ttl_seconds": 86400, "on_expire": "demote"},
        ),
    )
    assert r.json()["applied"] == 1
    got = _post(writer, "memory.get", _ident(ns, memory_key="rb_2")).json()
    assert (
        got["expires_at"]
        and got["on_expire"] == "demote"
        and got["expire_reason"] == "review in a day"
    )

    r = _post(
        writer,
        "memory.apply",
        _ident(
            ns,
            target={"search": {"query": "runbook failover password"}},
            action="lock",
            reason="freeze runbooks",
            limit=5,
            lock={"mode": "read_only"},
        ),
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["target"] == "search" and d["matched"] >= 1
    assert all(x["status"] == "would_apply" for x in d["rows"])
    keys = {x["memory_key"] for x in d["rows"]}
    assert "rb_1" in keys or "rb_2" in keys


# ---------------------------------------------------------------- protected rows

_PINNED = ("old_pin_0", "old_pin_1")
_VERIFIED = "old_verified"
_FILES = "old_files"
_PLAIN = tuple(f"old_{i}" for i in range(6))
_PROTECTED = (*_PINNED, _VERIFIED)


def _apply(c: httpx.Client, ns: str, target: dict, **more) -> httpx.Response:
    body = {"action": "delete", "reason": "old notes", "limit": 50, **more}
    return _post(c, "memory.apply", _ident(ns, target=target, **body))


def _text(key: str) -> str:
    # Unlike any other row's text, so no write is judged against a pinned peer.
    return f"{key} {uuid.uuid4().hex} {uuid.uuid4().hex}"


def _seed_old(c: httpx.Client, ns: str) -> None:
    """Ten rows tagged `old`: two pinned, one verified for its current content and one
    with file rules; and one row with another tag."""
    for key in (*_PLAIN, _VERIFIED):
        _set(c, ns, key, _text(key), ["old"])
    _set(c, ns, "other", _text("other"), ["kept"])
    with_files = _ident(
        ns,
        memory_key=_FILES,
        value=_text(_FILES),
        memory_type="semantic",
        tags=["old"],
        classify=False,
        files=["src/app.py"],
    )
    assert _post(c, "memory.set", with_files).status_code == 200
    for key in _PINNED:
        pin = _ident(
            ns,
            memory_key=key,
            value=_text(key),
            memory_type="semantic",
            tags=["old"],
            classify=False,
        )
        r = _post(c, "memory.pin", pin)
        assert r.status_code == 200 and r.json()["pinned"] is True, r.text
    r = _post(c, "memory.verify", _ident(ns, memory_key=_VERIFIED))
    assert r.status_code == 200 and r.json()["changed"] is True, r.text


def _marks(answer: dict) -> dict[str, tuple[bool, bool, bool]]:
    """Each row's three marks by key; a row that lacks one fails here."""
    return {
        row["memory_key"]: (row["pinned"], row["verified"], row["has_files"])
        for row in answer["rows"]
    }


_OLD = {"filter": {"tags_all": ["old"]}}
_OLD_UNPROTECTED = {"filter": {"tags_all": ["old"], "pinned": False, "verified": False}}
_NONE = (False, False, False)
_OLD_MARKS = {
    **dict.fromkeys(_PLAIN, _NONE),
    **dict.fromkeys(_PINNED, (True, False, False)),
    _VERIFIED: (False, True, False),
    _FILES: (False, False, True),
}


def _dry_run_marks_and_totals(c: httpx.Client, ns: str) -> None:
    _seed_old(c, ns)
    r = _apply(c, ns, _OLD)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] and d["matched"] == 10 and d["would_apply"] == 10 and not d["truncated"]
    assert _marks(d) == _OLD_MARKS
    assert d["protected"] == {"pinned": 2, "verified": 1, "has_files": 1}


def test_the_dry_run_marks_and_totals_pinned_verified_and_file_rows(
    writer: httpx.Client, ns: str
) -> None:
    """A preview of "everything tagged old" says which rows are pinned, verified or carry
    file rules, and totals each mark."""
    _dry_run_marks_and_totals(writer, ns)


def test_the_marks_hold_under_the_postgres_authority(
    writer: httpx.Client, ns: str, control_plane_url: str
) -> None:
    """With the rows' heads in Postgres the marks and totals are those of the heads."""
    health = httpx.get(f"{control_plane_url}/v1/health", timeout=10).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    _dry_run_marks_and_totals(writer, ns)


def test_predicates_false_leave_the_pinned_and_verified_rows_out(
    writer: httpx.Client, ns: str
) -> None:
    _seed_old(writer, ns)
    r = _apply(writer, ns, _OLD_UNPROTECTED)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 7 and sorted(_marks(d)) == sorted((*_PLAIN, _FILES))
    assert d["protected"] == {"pinned": 0, "verified": 0, "has_files": 1}

    # `true` keeps only the rows that carry the mark, and the predicates AND.
    only = {
        name: _apply(writer, ns, {"filter": {"tags_all": ["old"], name: True}}).json()
        for name in ("pinned", "verified", "has_files")
    }
    assert sorted(_marks(only["pinned"])) == sorted(_PINNED)
    assert list(_marks(only["verified"])) == [_VERIFIED]
    assert list(_marks(only["has_files"])) == [_FILES]
    without_files = {"tags_all": ["old"], "pinned": False, "verified": False, "has_files": False}
    d = _apply(writer, ns, {"filter": without_files}).json()
    assert sorted(_marks(d)) == sorted(_PLAIN)

    # Rows of which none carries both marks: zero rows, not an error.
    r = _apply(writer, ns, {"filter": {"tags_all": ["old"], "pinned": True, "verified": True}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 0 and d["rows"] == []
    assert d["protected"] == {"pinned": 0, "verified": 0, "has_files": 0}

    # A predicate that only narrows is not a filter alone.
    r = _apply(writer, ns, {"filter": {"pinned": False}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text
    assert "at least one predicate that selects" in r.text


def test_applying_expires_seven_and_the_pinned_and_verified_rows_remain(
    writer: httpx.Client, ns: str
) -> None:
    """A bulk expire with `pinned: false` and `verified: false` writes the seven other
    rows and leaves the pinned and the verified rows as they were."""
    _seed_old(writer, ns)
    before = {
        key: _post(writer, "memory.get", _ident(ns, memory_key=key)).json() for key in _PROTECTED
    }
    r = _apply(
        writer,
        ns,
        _OLD_UNPROTECTED,
        action="expire",
        expire={"ttl_seconds": 86400},
        dry_run=False,
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 7 and d["applied"] == 7 and d["failed"] == 0 and d["refused"] == 0
    for key in (*_PLAIN, _FILES):
        got = _post(writer, "memory.get", _ident(ns, memory_key=key)).json()
        assert got["expires_at"] and got["expire_reason"] == "old notes", key
    for key in _PROTECTED:
        got = _post(writer, "memory.get", _ident(ns, memory_key=key)).json()
        assert got["found"] and got["expires_at"] is None and got["expire_reason"] == "", key
        assert got["version"] == before[key]["version"], key


def test_a_row_attested_for_an_earlier_content_is_not_verified(
    writer: httpx.Client, ns: str
) -> None:
    _set(writer, ns, "fact", _text("fact"), ["old"])
    assert _post(writer, "memory.verify", _ident(ns, memory_key="fact")).json()["changed"] is True
    d = _apply(writer, ns, _OLD).json()
    assert _marks(d) == {"fact": (False, True, False)} and d["protected"]["verified"] == 1

    # Its value changes: the attestation is of the earlier content.
    _set(writer, ns, "fact", _text("fact"), ["old"])
    got = _post(writer, "memory.get", _ident(ns, memory_key="fact")).json()
    assert got["verified_by"] and got["verification"] == "stale"
    d = _apply(writer, ns, _OLD).json()
    assert _marks(d) == {"fact": _NONE} and d["protected"]["verified"] == 0
    kept = _apply(writer, ns, {"filter": {"tags_all": ["old"], "verified": False}}).json()
    assert list(_marks(kept)) == ["fact"]
    left_out = _apply(writer, ns, {"filter": {"tags_all": ["old"], "verified": True}}).json()
    assert left_out["matched"] == 0


def test_keys_and_search_targets_carry_the_marks(writer: httpx.Client, ns: str) -> None:
    _seed_old(writer, ns)
    keys = [_PINNED[0], _VERIFIED, _FILES, _PLAIN[0]]
    r = _apply(writer, ns, {"keys": keys})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["target"] == "keys" and _marks(d) == {key: _OLD_MARKS[key] for key in keys}
    assert d["protected"] == {"pinned": 1, "verified": 1, "has_files": 1}

    # The row's own text finds it; whatever else the search finds carries its marks too.
    pinned = _post(writer, "memory.get", _ident(ns, memory_key=_PINNED[0])).json()["value"]
    r = _apply(writer, ns, {"search": {"query": pinned}}, limit=20)
    assert r.status_code == 200, r.text
    d = r.json()
    marks = _marks(d)
    assert d["target"] == "search" and marks[_PINNED[0]] == (True, False, False)
    assert marks == {key: _OLD_MARKS.get(key, _NONE) for key in marks}
    assert d["protected"] == {
        "pinned": sum(m[0] for m in marks.values()),
        "verified": sum(m[1] for m in marks.values()),
        "has_files": sum(m[2] for m in marks.values()),
    }
    # A `keys` or `search` target has no predicate.
    r = _apply(writer, ns, {"keys": keys, "pinned": False})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text


def test_a_row_pinned_after_the_preview_is_left_out_by_the_enforcing_call(
    writer: httpx.Client, ns: str
) -> None:
    """The enforcing call selects again: a row pinned since the preview is not written
    to, and a row unpinned since is."""
    from tests.integration._eventually import wait_until

    for key in ("a", "b", "c"):
        _set(writer, ns, key, _text(key), ["old"])
    target = {"filter": {"tags_all": ["old"], "pinned": False}}

    def selecting_all() -> dict | None:
        answer = _apply(writer, ns, target).json()
        return answer if sorted(_marks(answer)) == ["a", "b", "c"] else None

    # A filter reads ClickHouse's copies, which under the Postgres authority hold a write
    # once its flush lands, a moment after it answered (docs/architecture/
    # storage-authority.md): the preview is read again until it selects the three.
    preview = wait_until(selecting_all, description="the preview to select a, b and c")
    assert preview["would_apply"] == 3

    value = _post(writer, "memory.get", _ident(ns, memory_key="b")).json()["value"]
    pin = _ident(
        ns, memory_key="b", value=value, memory_type="semantic", tags=["old"], classify=False
    )
    assert _post(writer, "memory.pin", pin).json()["pinned"] is True

    r = _apply(writer, ns, target, dry_run=False)
    assert r.status_code == 200, r.text
    d = r.json()
    assert sorted(_marks(d)) == ["a", "c"] and d["applied"] == 2
    assert _post(writer, "memory.get", _ident(ns, memory_key="b")).json()["found"]
    for key in ("a", "c"):
        assert not _post(writer, "memory.get", _ident(ns, memory_key=key)).json()["found"]


@pytest.mark.slow
def test_a_dry_run_of_1000_rows_carries_the_marks_inside_the_ops_budget(
    writer: httpx.Client, ns: str
) -> None:
    """1,000 matching rows, every fourth pinned and every fifth with file rules: one dry
    run at the op's row cap marks each row and answers inside the op's budget."""
    from server.settings.catalog import OP_BUDGETS_P99_MS

    entries = [
        {
            "memory_key": f"bulk_{i:04d}",
            "value": _text(f"bulk_{i:04d}"),
            "tags": ["old"],
            "pinned": i % 4 == 0,
            "files": ["src/app.py"] if i % 5 == 0 else [],
        }
        for i in range(1000)
    ]
    for start in range(0, 1000, 250):
        r = writer.post(
            "/v1/memory.bulk_set",
            json=_ident(ns, entries=entries[start : start + 250]),
            timeout=300.0,
        )
        assert r.status_code == 200 and len(r.json()["written"]) == 250, r.text

    assert _apply(writer, ns, _OLD, limit=1000).status_code == 200  # warm the caches
    started = time.perf_counter()
    r = _apply(writer, ns, _OLD, limit=1000)
    took_ms = (time.perf_counter() - started) * 1000
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched"] == 1000 and d["would_apply"] == 1000 and not d["truncated"]
    expected = {e["memory_key"]: (e["pinned"], False, bool(e["files"])) for e in entries}
    assert _marks(d) == expected
    assert d["protected"] == {"pinned": 250, "verified": 0, "has_files": 200}
    assert took_ms < OP_BUDGETS_P99_MS["memory.apply"], took_ms


# ---------------------------------------------------------------- writes racing a call

_ROW_CHANGED = "PRECONDITION_FAILED: the row changed during the call"
# Sends of one update: a 503 names the wait before the next.
_UPDATE_SENDS = 20
# An enforcing call writes its rows one at a time: 1,000 of them on a loaded host.
_CALL_S = 1800.0


async def _seed_tagged(c: httpx.AsyncClient, ns: str, keys: list[str], tag: str) -> None:
    for start in range(0, len(keys), 250):
        entries = [{"memory_key": k, "value": _text(k), "tags": [tag]} for k in keys[start:][:250]]
        body = _ident(ns, entries=entries)
        r = await past_rate_limit(lambda b=body: c.post("/v1/memory.bulk_set", json=b))
        assert r.status_code == 200 and len(r.json()["written"]) == len(entries), r.text


async def _update(c: httpx.AsyncClient, ns: str, key: str, tag: str) -> str | None:
    """Set `key` to a new value, sending again an update answered 503 (a write that lost
    the key to another one). The value when the update answered 200, else None."""
    value = _text(key)
    body = _ident(
        ns, memory_key=key, value=value, memory_type="semantic", tags=[tag], classify=False
    )
    for _ in range(_UPDATE_SENDS):
        r = await past_rate_limit(lambda: c.post("/v1/memory.set", json=body))
        if r.status_code == 200:
            return value
        assert r.status_code == 503, r.text
        await asyncio.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return None


async def _label_while_updating(
    control_plane_url: str, mint_test_token, ns: str, *, keys: list[str], raced: list[str], target
) -> dict:
    """Seed `keys` under the tag `old`, then label them in one enforcing call while a
    second client updates the value of each key of `raced`. Asserts what holds under any
    interleaving: no update that answered 200 is lost, and no row of the call failed."""
    headers = {
        "Authorization": "Bearer "
        + mint_test_token(org=ORG, namespaces=["*"], roles=["writer"], subject="w1")
    }
    async with (
        httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as first,
        httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=_CALL_S) as second,
    ):
        await _seed_tagged(first, ns, keys, "old")
        body = _ident(
            ns,
            target=target,
            action="label",
            reason="reviewed",
            dry_run=False,
            label={"tags": ["reviewed"]},
            **({} if "keys" in target else {"limit": len(keys)}),
        )

        async def updates() -> dict[str, str | None]:
            return {key: await _update(second, ns, key, "old") for key in raced}

        applied, updated = await asyncio.gather(
            past_rate_limit(lambda: first.post("/v1/memory.apply", json=body)), updates()
        )
        assert applied.status_code == 200, applied.text
        d = applied.json()
        assert d["matched"] == len(keys) and d["failed"] == 0, d
        assert d["applied"] + d["refused"] + d["noop"] == d["matched"], d
        for row in d["rows"]:
            assert row["status"] in ("applied", "refused"), row
            if row["status"] == "refused":
                assert row["detail"] == _ROW_CHANGED or row["detail"].startswith("locked "), row
        assert any(value is not None for value in updated.values())
        for key, value in updated.items():
            if value is None:
                continue  # no update of this key answered 200
            got = (await first.post("/v1/memory.get", json=_ident(ns, memory_key=key))).json()
            assert got["found"] and got["value"] == value, key
        # A row no other write touched carries the label.
        quiet = next(k for k in keys if k not in raced)
        got = (await first.post("/v1/memory.get", json=_ident(ns, memory_key=quiet))).json()
        assert sorted(got["tags"]) == ["old", "reviewed"], got
        return d


async def test_a_row_edited_during_an_apply_is_not_overwritten(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """200 keys labelled in one call while a second client updates the value of the last
    20: a label built from the head the call resolved never lands above an update, which
    would put the earlier value back."""
    keys = [f"note_{i:03d}" for i in range(200)]
    await _label_while_updating(
        control_plane_url, mint_test_token, ns, keys=keys, raced=keys[-20:], target={"keys": keys}
    )


@pytest.mark.slow
async def test_a_thousand_rows_with_writes_racing_apply_nothing_over_a_newer_head(
    control_plane_url: str, mint_test_token, ns: str
) -> None:
    """1,000 rows under one tag, labelled by filter in one call at the op's row cap while
    a second client updates every tenth key: every update that answered 200 is the value
    read back, every row is accounted for and none failed."""
    keys = [f"bulk_{i:04d}" for i in range(1000)]
    await _label_while_updating(
        control_plane_url,
        mint_test_token,
        ns,
        keys=keys,
        raced=keys[::10],
        target={"filter": {"tags_all": ["old"]}},
    )
