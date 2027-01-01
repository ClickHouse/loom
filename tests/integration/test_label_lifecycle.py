"""Labelled rows through a thread title, a snapshot and its restore, and an instance
transfer, against a real server and ClickHouse (docs/architecture/labels.md):

- a title that carries a lapsed removal is served to a reader who holds the removed
  namespace and to no other, in the thread list and the thread read;
- a snapshot holds a shadow row with its label, and its restore stores it in the target's
  shadow, readable only by a reader of its label, retiring the target's plain version of
  the key, so the key has one current version;
- a transfer lands a labelled row under its landed label namespace, leaves behind one
  labelled with an incarnation erased since, and its dry run refuses a label naming a
  namespace the target has and the plan does not land;
- an erasure of a label namespace erases the rows other namespaces hold labelled with it
  that its requester administers, counts the rest as outside its scope, and those stay
  hidden from a reader of the name made again; an org admin's later erasure of the name
  erases them, each key with its older plain version, and a thread title with no more
  than the title.

Seeds the shadow rows, their label sets and the removal entries straight to the store.
Skips without LOOM_BASE_URL and LOOM_CH_HOST, and under the Postgres authority, whose heads
the seed does not reach.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from server.core import set_ids
from server.core.naming import shadow_of
from tests.integration import _erasure_counts as erasure_counts
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, post
from tests.integration.test_instance_consolidation import _cli
from tests.integration.test_label_lapse_reads import (
    _ADOPTED_S,
    _adopted_everywhere,
    _removals,
    _skip_under_postgres,
)

_SEQ = " SETTINGS select_sequential_consistency = 1"


def _seed(ch_client: Any, sql: str, params: dict[str, Any]) -> None:
    """Run an `INSERT ... SELECT` seed, failing here when it wrote no row."""
    assert ch_client.command(sql, parameters=params).written_rows, sql


def _carry_title(ch_client: Any, org: str, namespace: str, entry: str) -> None:
    """Thread `t1`'s row stored again carrying the removal `entry`, as the titler stores a
    title written from turns that carry it."""
    _seed(
        ch_client,
        "INSERT INTO loom.conversation_threads SELECT * REPLACE"
        " (updated_at + 1 AS updated_at, [{entry:String}] AS reach_removed)"
        " FROM loom.conversation_threads FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND thread_id = 't1'",
        {"org": org, "ns": namespace, "entry": entry},
    )


def _thread_row(ch_client: Any, org: str, namespace: str) -> tuple[str, str, list[str]]:
    """Thread `t1`'s served row: (title, metadata, removals)."""
    rows = ch_client.query(
        "SELECT title, metadata, reach_removed FROM loom.conversation_threads FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND thread_id = 't1'" + _SEQ,
        parameters={"org": org, "ns": namespace},
    ).result_rows
    ((title, metadata, removals),) = rows
    return str(title), str(metadata), list(removals)


def _label_set(ch_client: Any, org: str, target: str, entry: str) -> int:
    """The label set of `entry` alone in `target`'s shadow; returns its id. Written before
    the first read or write of `target`, every process of the server reads it: each keeps a
    shadow's sets for a time."""
    set_id = set_ids.set_id((entry,))
    ch_client.insert(
        "loom.label_sets",
        [[org, shadow_of(target), set_id, [entry], "test-suite", 0]],
        column_names=["org", "namespace", "label_set_id", "input_namespaces", "actor", "removed"],
    )
    return set_id


def _shadow_copy(ch_client: Any, org: str, source: str, key: str, target: str, entry: str) -> int:
    """The memory `key` of `source` stored again in `target`'s shadow labelled `entry`, with
    the label set it needs; returns the set id."""
    set_id = _label_set(ch_client, org, target, entry)
    params = {
        "org": org,
        "src": source,
        "key": key,
        "shadow": shadow_of(target),
        "entry": entry,
        "sid": set_id,
    }
    # The source row is picked in an inner query: the REPLACE alias shadows `namespace`.
    _seed(
        ch_client,
        "INSERT INTO loom.memory SELECT * REPLACE ({shadow:String} AS namespace,"
        " version + 1 AS version, [{entry:String}] AS input_namespaces,"
        " {sid:UInt64} AS label_set_id) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {src:String} AND memory_key = {key:String})",
        params,
    )
    return set_id


def _live(ch_client: Any, org: str, target: str, key: str) -> list[tuple[str, list[str], int]]:
    """Each live head of `key` under `target` and its shadow: (namespace, entries, set id)."""
    rows = ch_client.query(
        "SELECT namespace, input_namespaces, label_set_id FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace IN {names:Array(String)}"
        " AND memory_key = {key:String} AND tombstoned_at IS NULL ORDER BY namespace" + _SEQ,
        parameters={"org": org, "names": [target, shadow_of(target)], "key": key},
    ).result_rows
    return [(str(ns), list(entries), int(sid)) for ns, entries, sid in rows]


def _found(base: str, token: str, org: str, namespace: str, key: str) -> bool:
    at = {"org": org, "namespace": namespace, "agent": "a", "memory_key": key}
    r = post(base, token, "memory.get", at)
    assert r.status_code == 200, r.text[:300]
    return bool(r.json().get("found"))


@pytest.mark.slow
def test_a_title_carrying_a_lapsed_removal_is_hidden_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-title"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    at = {"org": org, "namespace": target}
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer", "admin"])
    ok(control_plane_url, writer, "conversation.set_logging", {**at, "enabled": True})
    thread = {**at, "agent": "bot", "thread_id": "t1"}
    ok(control_plane_url, writer, "conversation.create", {**thread, "title": "Release plan"})
    ok(
        control_plane_url,
        writer,
        "conversation.append",
        {**thread, "role": "user", "content": "When does the release ship?"},
    )
    # The title as the titler stores it from turns that carry a removal, which lapsed:
    # the target has no default label.
    _carry_title(ch_client, org, target, f"{removed}#0:default_label")
    _removals(ch_client, org, target, removed)
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])

    def titles(token: str) -> dict[str, str]:
        out = ok(control_plane_url, token, "conversation.threads", at)
        return {t["thread_id"]: t["title"] for t in out["threads"]}

    def title(token: str) -> str:
        read = {**at, "agent": "*", "thread_id": "t1"}
        return str(ok(control_plane_url, token, "conversation.get", read)["title"])

    # Each process of the server adopts the removal in its own time.
    wait_until(
        lambda: titles(lacking) == {"t1": ""}, max_wait=_ADOPTED_S, description="title hidden"
    )
    wait_until(
        lambda: all(title(lacking) == "" for _ in range(12)),
        max_wait=_ADOPTED_S,
        description="title hidden alone",
    )
    assert titles(holding) == {"t1": "Release plan"}
    assert title(holding) == "Release plan"


@pytest.mark.slow
def test_a_restore_keeps_a_rows_label_and_one_current_version_of_its_key(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-restore"), uuid.uuid4().hex[:6]
    source, label, scratch, copy = (f"{n}-{tag}" for n in ("src", "ops", "scratch", "copy"))
    admin = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin", "org_admin"])
    for ns, key in ((source, "deploys"), (scratch, "plan"), (copy, "plan")):
        row = {"org": org, "namespace": ns, "agent": "a", "memory_key": key}
        ok(control_plane_url, admin, "memory.set", {**row, "value": f"the {ns} {key} note"})
    entry = f"{label}#0"
    set_id = _shadow_copy(ch_client, org, scratch, "plan", source, entry)
    # The set was stored past the server, whose processes may hold the shadow's sets from
    # before it.
    _adopted_everywhere(time.monotonic())

    snapshot = ok(control_plane_url, admin, "namespace.snapshot", {"org": org, "namespace": source})
    labelled = {m["memory_key"]: m["input_namespaces"] for m in snapshot["memories"]}
    assert labelled == {"deploys": [], "plan": [entry]}
    restore = {"org": org, "target_namespace": copy, "payload": snapshot}
    assert ok(control_plane_url, admin, "namespace.restore", restore)["restored"] is True

    # The labelled row lands in the copy's shadow, and the copy's plain version of its key
    # is retired: one current version.
    assert _live(ch_client, org, copy, "plan") == [(shadow_of(copy), [entry], set_id)]
    assert _live(ch_client, org, copy, "deploys") == [(copy, [], 0)]
    lacking = mint_test_token(org=org, namespaces=[copy], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[copy, label], roles=["viewer"])
    assert _found(control_plane_url, lacking, org, copy, "deploys")
    assert not _found(control_plane_url, lacking, org, copy, "plan")
    wait_until(
        lambda: _found(control_plane_url, holding, org, copy, "plan"),
        max_wait=_ADOPTED_S,
        description="the restored row read by a reader of its label",
    )


@pytest.mark.slow
@pytest.mark.usefixtures("ch_target_required")
def test_a_transfer_moves_a_label_to_its_landing_and_leaves_an_erased_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    _skip_under_postgres(control_plane_url)
    src_org, dst_org, held_org = (unique_org(f"label-{n}") for n in ("src", "dst", "held"))
    admin = mint_test_token(org=src_org, namespaces=["*"], roles=["writer", "admin", "org_admin"])
    for ns, key in (("team", "deploys"), ("ops", "runbook"), ("scratch", "plan")):
        row = {"org": src_org, "namespace": ns, "agent": "a", "memory_key": key}
        ok(control_plane_url, admin, "memory.set", {**row, "value": f"the {ns} {key} note"})
    ok(
        control_plane_url,
        admin,
        "memory.set",
        {"org": src_org, "namespace": "scratch", "agent": "a", "memory_key": "old"}
        | {"value": "a note read from an erased namespace"},
    )
    # `ops` stands as it was; `hr` was erased and made again (incarnation 7) since a row
    # was labelled with its earlier incarnation, which no reader holds.
    _shadow_copy(ch_client, src_org, "scratch", "plan", "team", "ops#0")
    _shadow_copy(ch_client, src_org, "scratch", "old", "team", "hr#5")
    ch_client.insert(
        "loom.namespace_incarnations",
        [[src_org, "hr", 7, 7]],
        column_names=["org", "namespace", "incarnation", "version"],
    )

    whole, only_team = tmp_path / "whole", tmp_path / "team"
    for out, only in ((whole, []), (only_team, ["--namespace", "team"])):
        done = _cli("export", "--org", src_org, *only, "--out", str(out))
        assert done.returncode == 0, done.stderr

    # The whole org: `ops` lands, so the row names its landing; the row labelled with the
    # erased incarnation stays behind.
    mapping = tmp_path / "map.yaml"
    mapping.write_text(yaml.safe_dump({"orgs": {src_org: dst_org}}))
    dry = _cli("import", "--bundle", str(whole), "--map", str(mapping))
    assert dry.returncode == 0, dry.stdout + dry.stderr
    digest = next(line.split()[1] for line in dry.stdout.splitlines() if line.startswith("plan "))
    run = _cli(
        "import", "--bundle", str(whole), "--map", str(mapping), "--apply", "--expect-plan", digest
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert '"memories_of_erased_labels": 1' in run.stdout
    assert _live(ch_client, dst_org, "team", "plan") == [
        (shadow_of("team"), ["ops#0"], set_ids.set_id(("ops#0",)))
    ]
    assert _live(ch_client, dst_org, "team", "old") == []

    # A bundle of `team` alone, into an org with a namespace `ops` of its own: the label
    # would name that namespace, so the plan refuses until `ops` is mapped or skipped.
    held_admin = mint_test_token(org=held_org, namespaces=["*"], roles=["writer", "admin"])
    row = {"org": held_org, "namespace": "ops", "agent": "a", "memory_key": "own"}
    ok(control_plane_url, held_admin, "memory.set", {**row, "value": "the target's own note"})
    mapping.write_text(yaml.safe_dump({"orgs": {src_org: held_org}}))
    refused = _cli("import", "--bundle", str(only_team), "--map", str(mapping))
    assert refused.returncode != 0
    assert "labelled with 'ops'" in refused.stdout + refused.stderr


def _seed_removal_row(ch_client: Any, org: str, source: str, key: str, entry: str) -> None:
    """The memory `key` of `source` stored again carrying the removal `entry`."""
    _seed(
        ch_client,
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed) FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {src:String} AND memory_key = {key:String}",
        {"org": org, "src": source, "key": key, "entry": entry},
    )


def _stored(ch_client: Any, org: str, namespace: str, key: str) -> int:
    """The stored versions of `key` in `namespace`, of any state."""
    rows = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String}" + _SEQ,
        parameters={"org": org, "ns": namespace, "key": key},
    ).result_rows
    return int(rows[0][0])


@pytest.mark.slow
def test_an_erasure_of_a_label_namespace_reaches_its_labelled_rows_within_its_plan(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-erase"), uuid.uuid4().hex[:6]
    label, mine, other = (f"{n}-{tag}" for n in ("ops", "mine", "other"))
    admin = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin", "org_admin"])
    _label_set(ch_client, org, mine, f"{label}#0")
    for ns, key in ((label, "seed"), (mine, "plan"), (other, "plan")):
        row = {"org": org, "namespace": ns, "agent": "a", "memory_key": key}
        ok(control_plane_url, admin, "memory.set", {**row, "value": f"the {ns} {key} note"})
    # A row of `mine`'s shadow labelled with the label namespace, and a row and a thread
    # title of `other` carrying a removal of it.
    _shadow_copy(ch_client, org, mine, "plan", mine, f"{label}#0")
    _seed_removal_row(ch_client, org, other, "plan", f"{label}#0:default_label")
    at = {"org": org, "namespace": other}
    ok(control_plane_url, admin, "conversation.set_logging", {**at, "enabled": True})
    thread = {**at, "agent": "bot", "thread_id": "t1", "metadata": {"team": "web"}}
    ok(control_plane_url, admin, "conversation.create", {**thread, "title": "Release plan"})
    _carry_title(ch_client, org, other, f"{label}#0:default_label")
    _removals(ch_client, org, other, label)
    _title, metadata, _carried = _thread_row(ch_client, org, other)

    # An admin of the label namespace and of `mine` alone: `other`'s row is outside.
    scoped = mint_test_token(org=org, namespaces=[label, mine], roles=["writer", "admin"])
    erase = {"org": org, "scope_type": "namespace", "scope_value": label, "requester": "t"}
    first = ok(control_plane_url, scoped, "erasure.request", erase)
    assert first["status"] == "completed", first
    status = ok(control_plane_url, scoped, "erasure.status", {"erasure_id": first["erasure_id"]})
    erasure_counts.withheld(status, org_admin=False)
    assert erasure_counts.derived_outside(ch_client, first["erasure_id"]) == 2
    assert _stored(ch_client, org, shadow_of(mine), "plan") == 0
    assert _stored(ch_client, org, other, "plan") > 0

    # The name is made again: a reader of it and of `other` holds the new incarnation, not
    # the one `other`'s row was removed from, so the row stays hidden from them.
    row = {"org": org, "namespace": label, "agent": "a", "memory_key": "again"}
    ok(control_plane_url, admin, "memory.set", {**row, "value": "a new note"})
    holding = mint_test_token(org=org, namespaces=[other, label], roles=["viewer"])
    wait_until(
        lambda: not _found(control_plane_url, holding, org, other, "plan"),
        max_wait=_ADOPTED_S,
        description="the old incarnation's row hidden from a reader of the new one",
    )
    assert _found(control_plane_url, holding, org, label, "again")

    # An org admin then erases the name: the earlier incarnation's row of `other` is
    # reached and erased with its key's plain version, which is not served again.
    second = ok(control_plane_url, admin, "erasure.request", erase)
    assert second["status"] == "completed", second
    status = ok(control_plane_url, admin, "erasure.status", {"erasure_id": second["erasure_id"]})
    # the org holds labelled rows, which its admin is told no count beside
    erasure_counts.withheld(status, org_admin=False)
    assert erasure_counts.derived_outside(ch_client, second["erasure_id"]) == 0
    assert _stored(ch_client, org, other, "plan") == 0
    assert not _found(control_plane_url, admin, org, other, "plan")
    # The thread keeps its row and its metadata, and loses the title it derived.
    assert _thread_row(ch_client, org, other) == ("", metadata, [])
