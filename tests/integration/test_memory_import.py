"""memory.import end to end through the Python SDK's generated client
(`agent.client.memory.import_`), as test_memory_bulk.py drives memory.bulk_set: items
written under keys derived from their text and stamped `imported`, an item's end stored
as memory.set stores it, re-runs that add no version, an item its owner deleted or
rejected that a re-run leaves so, a proposal left on trial, a dry run that writes
nothing, a long item found by a passage past its excerpt, each refusal named on its
entry, categories linked or noted, a rescinded link left rescinded and a hash-only audit
trail. Over raw HTTP and MCP: the exact 422 past 200 entries, a token bounded to one
user, and the tool a gateway calls with the identity its token carries."""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("mimport")
AGENT = "importer"
# A bot's entry declares where it came from: these items come from outside Loom.
EXTERNAL: dict[str, Any] = {"labels": []}


def _key(text: str) -> str:
    return "import:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _ns() -> str:
    return f"imp-{uuid.uuid4().hex[:6]}"


def _outcomes(out: dict[str, Any]) -> list[tuple[str, str]]:
    return [(r["outcome"], r.get("reason", "")) for r in out["results"]]


def _entries(*texts: str) -> dict[str, Any]:
    return {"entries": [{"value": t, **EXTERNAL} for t in texts]}


@pytest.mark.asyncio
async def test_each_item_is_written_under_its_text_key_as_imported(
    control_plane_url: str, ch_client
) -> None:
    from loom import Agent

    dog, deploys = "Dog is Biscuit.", "Deploys happen on Tuesday."
    body = {
        "entries": [
            {
                "value": dog,
                **EXTERNAL,
                "tags": ["pets"],
                "valid_at": "2021-03-04T05:06:07Z",
                "source_trace": "n/7",
            },
            {"value": deploys, **EXTERNAL},
        ]
    }
    ns = _ns()
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        out = await a.client.memory.import_(body)
        got = await a.call("memory.get", memory_key=_key(dog))
    assert out["totals"] == {"written": 2, "held": 0, "skipped": 0, "refused": 0}, out
    assert [r["key"] for r in out["results"]] == [_key(dog), _key(deploys)]
    assert got["found"] is True and got["value"] == dog
    assert got["source_class"] == "imported" and got["tags"] == ["pets"]
    assert (got["agent"], got["user_id"], got["session_id"]) == (AGENT, "-", "-")
    assert got["content_sha256"] == hashlib.sha256(json.dumps(dog).encode()).hexdigest()
    assert (got["status"], got["memory_type"], got["sensitivity"]) == ("active", "semantic", "")
    assert str(got["valid_at"]).startswith("2021-03-04T05:06:07")
    assert not str(got["created_at"]).startswith("2021-03-04")
    traces = ch_client.query(
        "SELECT memory_key, source_trace FROM loom.memory FINAL "
        "WHERE org = {o:String} AND namespace = {n:String}",
        parameters={"o": ORG, "n": ns},
    ).result_rows
    assert dict(traces) == {_key(dog): "n/7", _key(deploys): _key(deploys)}


# A passage no excerpt of the item holds: the test embedder scores a query by shared
# character trigrams, so this text finds the chunk that holds it and not the item's first
# 1,200 characters.
_TAIL = "quillwort brackish semaphore tessellates the archive ledger under a rotating lease"


@pytest.mark.asyncio
async def test_a_long_item_is_found_by_a_passage_past_its_excerpt(control_plane_url: str) -> None:
    from loom import Agent

    head = " ".join(
        f"Note {i}: the nightly export retries a failed upload and the queue drains by morning."
        for i in range(58)
    )
    item = f"{head}\n\n{_TAIL}"
    assert 4800 < len(item) < 5200 and item.index(_TAIL) > 1200
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        dry = await a.client.memory.import_({**_entries(item), "dry_run": True})
        assert (dry["chunked"], dry["clipped"]) == (1, 0), dry
        out = await a.client.memory.import_(_entries(item))
        assert _outcomes(out) == [("written", "")], out
        assert (out["chunked"], out["clipped"]) == (1, 0), out
        query = {"query": _TAIL, "top_k": 10, "chunk_max_share": 1.0, "auto_touch": False}

        async def found() -> list[dict[str, Any]] | None:
            hits = (await a.call("memory.search", query))["results"]
            ours = [
                h
                for h in hits
                if h["memory_key"] == _key(item) or h.get("parent_memory_key") == _key(item)
            ]
            return ours or None

        hits = await eventually(found, description="the item to be found past its excerpt")
    for h in hits:
        if h["memory_key"] != _key(item):  # a chunk of the item names it
            assert h["source"] == "chunk", h
            assert h["memory_key"].startswith(f"chunk:memory.set:{_key(item)}:"), h


@pytest.mark.asyncio
async def test_reruns_write_no_new_version(control_plane_url: str) -> None:
    from loom import Agent

    body = _entries("Dog is Biscuit.", "Deploys happen on Tuesday.")
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        assert (await a.client.memory.import_(body))["totals"]["written"] == 2
        for _ in range(3):
            again = await a.client.memory.import_(body)
            assert _outcomes(again) == [("skipped", "unchanged")] * 2, again
        history = await a.call("memory.history", memory_key=_key("Dog is Biscuit."))
    assert len(history["rows"]) == 1, history


@pytest.mark.asyncio
async def test_a_rerun_leaves_an_item_its_owner_deleted_deleted(control_plane_url: str) -> None:
    from loom import Agent

    text = "The staging cluster runs in eu-west-1."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        assert (await a.client.memory.import_(_entries(text)))["totals"]["written"] == 1
        await a.call("memory.delete", memory_key=_key(text))
        again = await a.client.memory.import_(_entries(text))
        got = await a.call("memory.get", memory_key=_key(text))
    assert _outcomes(again) == [("skipped", "deleted")], again
    assert got["found"] is False


@pytest.mark.asyncio
async def test_a_rerun_leaves_a_rejected_item_rejected(control_plane_url: str) -> None:
    from loom import Agent

    text = "The build server is called hal."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        assert (await a.client.memory.import_(_entries(text)))["totals"]["written"] == 1
        await a.call("memory.reject", memory_key=_key(text), rejection_reason="wrong host")
        again = await a.client.memory.import_(_entries(text))
    assert _outcomes(again) == [("skipped", "rejected")], again


@pytest.mark.asyncio
async def test_a_rerun_leaves_an_item_its_owner_corrected_corrected(control_plane_url: str) -> None:
    from loom import Agent

    text = "The on-call rotation changes on Mondays."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        await a.client.memory.import_(_entries(text))
        got = await a.call("memory.get", memory_key=_key(text))
        await a.call(
            "memory.update_by_id",
            memory_id=got["memory_id"],
            value="The on-call rotation changes on Tuesdays.",
        )
        again = await a.client.memory.import_(_entries(text))
        after = await a.call("memory.get", memory_key=_key(text))
    assert _outcomes(again) == [("skipped", "revised")], again
    assert after["value"] == "The on-call rotation changes on Tuesdays."


@pytest.mark.asyncio
async def test_a_rerun_naming_another_sensitivity_keeps_the_stored_level(
    control_plane_url: str,
) -> None:
    from loom import Agent

    text = "The team offsite is in Lisbon."
    item = {"value": text, "sensitivity": "low", **EXTERNAL}
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        await a.client.memory.import_({"entries": [item]})
        same = await a.client.memory.import_({"entries": [item]})
        other = await a.client.memory.import_({"entries": [{**item, "sensitivity": "medium"}]})
        got = await a.call("memory.get", memory_key=_key(text))
    assert _outcomes(same) == [("skipped", "unchanged")], same
    assert _outcomes(other) == [("skipped", "sensitivity_kept")], other
    assert got["sensitivity"] == "low"


@pytest.mark.asyncio
async def test_an_items_end_is_stored_as_memory_set_stores_it(
    control_plane_url: str, ch_client
) -> None:
    """The entry's `valid_to` lands in the column a memory.set with the same `valid_to`
    writes, so a search drops the ended item while a key read returns it, and a re-run
    neither brings it back nor takes another end."""
    from loom import Agent

    # Texts that share a word and state no common attribute, so no conflict check pairs them.
    ended, open_ = "Porto warehouse closed for the winter.", "Porto ferry tickets sell at the pier."
    end = "2024-03-01T02:00:00+02:00"
    body = {
        "entries": [
            {"value": ended, "valid_at": "2023-11-01T00:00:00Z", "valid_to": end},
            {"value": open_},
        ]
    }
    ns = _ns()
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        # Each import's answer is checked before the waits below, so a refusal fails on its
        # reason, not on a timeout.
        out = await a.client.memory.import_(body)
        assert _outcomes(out) == [("written", ""), ("written", "")], out
        assert out["valid_to_written"] == 1
        await a.call(
            "memory.set",
            memory_key="canteen_hours",
            value="The canteen opens at noon.",
            valid_to=end,
        )
        got = await a.call("memory.get", memory_key=_key(ended))
        same = await a.client.memory.import_(body)
        assert _outcomes(same) == [("skipped", "unchanged")] * 2 and same["valid_to_written"] == 0
        other = await a.client.memory.import_(
            {"entries": [{"value": ended, "valid_to": "2025-03-01T00:00:00Z"}]}
        )
        assert _outcomes(other) == [("skipped", "valid_to_kept")], other
        query = {"query": "Porto", "top_k": 10, "auto_touch": False}

        async def served() -> set[str] | None:
            keys = {h["memory_key"] for h in (await a.call("memory.search", query))["results"]}
            return keys if _key(open_) in keys else None

        found = await eventually(served, description="the imported vectors to be searchable")

    async def stored_ends() -> dict[str, Any] | None:
        # Under the Postgres authority a row lands in ClickHouse once it is published.
        rows = dict(
            ch_client.query(
                "SELECT memory_key, valid_to FROM loom.memory FINAL "
                "WHERE org = {o:String} AND namespace = {n:String}",
                parameters={"o": ORG, "n": ns},
            ).result_rows
        )
        return rows if {_key(ended), _key(open_), "canteen_hours"} <= rows.keys() else None

    ends = await eventually(stored_ends, description="the three rows to be published")
    assert got["found"] is True and str(got["valid_to"]).startswith("2024-03-01T00:00:00")
    assert ends[_key(ended)] == ends["canteen_hours"]
    assert ends[_key(ended)].replace(tzinfo=None) == datetime(2024, 3, 1)
    assert ends[_key(open_)] is None
    assert _key(ended) not in found


@pytest.mark.asyncio
async def test_an_item_on_trial_is_left_proposed(control_plane_url: str) -> None:
    from loom import Agent

    text = "Code freeze starts on the 20th."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        await a.call("memory.set", memory_key=_key(text), value=text, proposed=True)
        out = await a.client.memory.import_(_entries(text))
    assert _outcomes(out) == [("skipped", "proposed")], out


@pytest.mark.asyncio
async def test_a_dry_run_writes_nothing(control_plane_url: str, ch_client) -> None:
    from loom import Agent

    ns = _ns()
    value = "The staging cluster runs in us-east-2."
    body = {"entries": [{"value": value, "category": "infra", **EXTERNAL}], "dry_run": True}
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        await a.call("namespace.register_category", name="infra", description="Hosts.")
        out = await a.client.memory.import_(body)
    assert out["dry_run"] is True and _outcomes(out) == [("written", "")], out
    for table in ("memory", "memory_embeddings", "memory_categories", "audit_log"):
        rows = ch_client.query(
            f"SELECT count() FROM loom.{table} WHERE org = {{o:String}} AND namespace = {{n:String}}"
            + (" AND event_type LIKE 'memory.%'" if table == "audit_log" else ""),
            parameters={"o": ORG, "n": ns},
        ).result_rows
        assert rows[0][0] == 0, table


@pytest.mark.asyncio
async def test_a_rerun_from_another_session_writes_nothing(control_plane_url: str) -> None:
    from loom import Agent

    text = "Backups run nightly at 02:00."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        first = await a.call("memory.import", _entries(text), session_id="s1")
        again = await a.call("memory.import", _entries(text), session_id="s2")
        history = await a.call("memory.history", memory_key=_key(text), session_id="s1")
    assert _outcomes(first) == [("written", "")], first
    assert _outcomes(again) == [("skipped", "unchanged")], again
    assert len(history["rows"]) == 1, history


@pytest.mark.asyncio
async def test_each_refusal_and_held_entry_is_named_on_its_entry(
    control_plane_url: str,
) -> None:
    from loom import Agent

    plain, secret = "The office plant is a ficus.", "The launch code is zq-1."
    pinned, kept = "The release train leaves on Mondays.", "The wiki lives at docs.example.test."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        await a.call("blacklist.add", pattern="launch code")
        # The key the pinned item's text derives already holds other pinned text: revised.
        await a.call("memory.pin", memory_key=_key(pinned), value="Trains leave daily.")
        # The same text is stored under another key of the identity.
        await a.call("memory.set", memory_key="wiki_location", value=kept)
        out = await a.client.memory.import_(_entries(plain, secret, pinned, kept))
        refused = await a.call("memory.get", memory_key=_key(secret))
        revised = await a.call("memory.get", memory_key=_key(pinned))
    assert _outcomes(out) == [
        ("written", ""),
        ("refused", "blacklist"),
        ("skipped", "revised"),
        ("held", "identity_duplicate"),
    ], out
    assert out["totals"] == {"written": 1, "held": 1, "skipped": 1, "refused": 1}
    assert refused["found"] is False and revised["value"] == "Trains leave daily."


@pytest.mark.asyncio
async def test_a_pinned_memorys_own_text_is_held_by_it_and_competes_with_nothing(
    control_plane_url: str,
) -> None:
    """The pinned memory's exact text, imported by the same identity: identity dedup
    matches it by content hash before any embedding is compared, so in every
    environment the entry is held by the pinned row, nothing lands under the import key,
    and the pin and the value stand. A merely close text is judged by the conflict
    check's similarity, which an embedder decides; the unit tests script that verdict."""
    from loom import Agent

    text = "Production deploys happen on Tuesday and Thursday, never on Friday."
    async with Agent(org=ORG, namespace=_ns(), agent=AGENT, base_url=control_plane_url) as a:
        await a.call("memory.pin", memory_key="deploy_policy", value=text)
        out = await a.client.memory.import_(_entries(text))
        pinned = await a.call("memory.get", memory_key="deploy_policy")
        imported = await a.call("memory.get", memory_key=_key(text))
    assert _outcomes(out) == [("held", "identity_duplicate")], out
    assert out["results"][0]["held_by"] == "deploy_policy"
    assert imported["found"] is False
    assert (pinned["value"], pinned["pinned"]) == (text, True)


@pytest.mark.asyncio
async def test_a_registered_category_is_linked_and_an_unregistered_one_noted(
    control_plane_url: str, ch_client
) -> None:
    from loom import Agent

    ns = _ns()
    dog, cat = "Dog is Biscuit.", "Cat is Miso."
    body = {
        "entries": [
            {"value": dog, "category": "pets", **EXTERNAL},
            {"value": cat, "category": "unknown", **EXTERNAL},
        ]
    }
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        await a.call("namespace.register_category", name="pets", description="Animals at home.")
        out = await a.client.memory.import_(body)
    assert [(r["outcome"], r.get("note", "")) for r in out["results"]] == [
        ("written", ""),
        ("written", "category_unregistered"),
    ], out
    rows = ch_client.query(
        "SELECT memory_key FROM loom.memory_categories FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        parameters={"o": ORG, "n": ns},
    ).result_rows
    assert [r[0] for r in rows] == [_key(dog)]


@pytest.mark.asyncio
async def test_a_rerun_leaves_a_rescinded_category_link_rescinded(
    control_plane_url: str, ch_client
) -> None:
    from loom import Agent

    ns = _ns()
    body = {"entries": [{"value": "Dog is Biscuit.", "category": "pets", **EXTERNAL}]}
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        await a.call("namespace.register_category", name="pets", description="Animals at home.")
        await a.client.memory.import_(body)
        await a.call(
            "memory.assign_category",
            memory_key=_key("Dog is Biscuit."),
            category_name="pets",
            tombstone=True,
        )
        again = await a.client.memory.import_(body)
    assert [(r["outcome"], r["note"]) for r in again["results"]] == [
        ("skipped", "category_rescinded")
    ], again
    live = ch_client.query(
        "SELECT count() FROM loom.memory_categories FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        parameters={"o": ORG, "n": ns},
    ).result_rows
    assert live[0][0] == 0


@pytest.mark.asyncio
async def test_a_token_bounded_to_one_user_links_no_category(
    control_plane_url: str, ch_client, mint_test_token
) -> None:
    from loom import Agent

    ns = _ns()
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        await a.call("namespace.register_category", name="pets", description="Animals at home.")
    token = mint_test_token(org=ORG, namespaces=[ns], subject="importer", read_user_id="u1")
    body = {
        "org": ORG,
        "namespace": ns,
        "agent": AGENT,
        "user_id": "u1",
        "entries": [{"value": "Dog is Biscuit.", "category": "pets", **EXTERNAL}],
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        r = await c.post(
            "/v1/memory.import", json=body, headers={"Authorization": f"Bearer {token}"}
        )
    assert r.status_code == 200, r.text[:400]
    assert [(x["outcome"], x["note"]) for x in r.json()["results"]] == [
        ("written", "category_refused")
    ]
    links = ch_client.query(
        "SELECT count() FROM loom.memory_categories "
        "WHERE org = {o:String} AND namespace = {n:String}",
        parameters={"o": ORG, "n": ns},
    ).result_rows
    assert links[0][0] == 0


@pytest.mark.asyncio
async def test_the_audit_trail_holds_keys_and_hashes_never_the_text(
    control_plane_url: str, ch_client
) -> None:
    from loom import Agent

    ns = _ns()
    secret = f"the vault phrase is {uuid.uuid4().hex}"
    async with Agent(org=ORG, namespace=ns, agent=AGENT, base_url=control_plane_url) as a:
        await a.call("namespace.register_category", name="secrets", description="Private notes.")
        out = await a.client.memory.import_(
            {"entries": [{"value": secret, "category": "secrets", **EXTERNAL}]}
        )
    assert out["totals"]["written"] == 1, out
    rows = ch_client.query(
        "SELECT event_type, subject FROM loom.audit_log "
        "WHERE org = {o:String} AND namespace = {n:String} "
        "AND event_type IN ('memory.bulk_set', 'memory.import')",
        parameters={"o": ORG, "n": ns},
    ).result_rows
    subjects = dict(rows)
    bulk = subjects["memory.bulk_set"]
    assert _key(secret) in bulk and "content_sha256" in bulk
    assert _key(secret) in subjects["memory.import"]
    assert all(secret not in s for s in subjects.values())


def test_the_gateway_calls_the_mcp_tool_with_the_identity_its_token_carries(
    control_plane_url: str, mint_test_token
) -> None:
    ns = _ns()
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="gateway")
    value = "Lunch is at noon on Fridays."
    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_memory_import", "arguments": {"namespace": ns, **_entries(value)}},
    }
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        r = c.post(
            "/mcp",
            json=rpc,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
    assert r.status_code == 200, r.text[:400]
    result = r.json()["result"]
    assert not result.get("isError"), result
    sc = result["structuredContent"]
    assert sc["totals"]["written"] == 1 and sc["results"][0]["key"] == _key(value), sc


def test_more_than_200_entries_are_refused(control_plane_url: str, mint_test_token) -> None:
    ns = _ns()
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="importer")
    body = {
        "org": ORG,
        "namespace": ns,
        "agent": AGENT,
        "entries": [{"value": f"fact {i}"} for i in range(201)],
    }
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        r = c.post("/v1/memory.import", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 422, r.text[:400]
    errors = r.json()["detail"]["errors"]
    assert [(e["loc"], e["type"]) for e in errors] == [(["entries"], "too_long")]
