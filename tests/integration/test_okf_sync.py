"""`loom export` → `loom import` against a server: from one tenant to another, as the
scheduled private → public copy runs it, with a viewer token on the source and a writer
token on the target (a second import of the same bundle writes no version and no audit row,
a `high` row stays home, and `--prune` removes a copy whose source was deleted while rows
other writers put in the target, under another agent or under the import's own agent name,
stay; a row rejected at the source, which leaves the bundle and the copy as a deleted one
does and keeps no later export from being complete; a link removed at the source leaves
the target with the import's own row of it,
while another author's row of that link, a link made by hand and a link between rows of
another agent stay); every namespace into one folder and back under each row's writer; a bundle
coming home to the namespace it was exported from; a row that names a source resource, which a
second import leaves at its version and reinforcement count; a pinned row with files and an older
row of its key, copied to another namespace, one beside its duplicates, one beside another
user's row with its text, and one retired by a decision at the source; two concepts the
target merges into rows of its own, one with a row's text and one that differs from a row
in case and punctuation, which reinforce those rows once over three imports; a copy deleted at
the target, which stays deleted and fails no run, beside one marked wrong there, which
stays rejected until its content changes at the source; a copy a prune removed, whose text
is written again when its concept returns or its key is renamed at the source, and which
leaves the target's own row of that text editable; a raw chunk that quotes the deleted
copy, which is left out while the chunk beside it is written; a raw chunk an import wrote,
which carries the mark of its file, beside a chunk of the target's own, which keeps its
source; the chunks and digests of
one call under one user and under two, of which those that quote a text their own user
deleted are left out and no other; two tenants that both write and exchange their own rows
through a folder each (`loom export --own`), for three rounds, through each delete and each
edit of a copy, and when one of them holds copies only; a restore of a namespace that
holds the session digests of three agents, which stores each under its own agent with its
keys in the order the source holds them, and such a bundle coming home, which stores no
digest of a session its namespace wrote in; rows the target stores with other
tags or another type
than the bundle sends, which are written once; and the commands with no token on a server
without sign-in, as Loom Lite runs, which also move the memories of org `*` into a named
org, and a call's `-`, which names the org the call acts in."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid
from operator import itemgetter
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.memory.domain import okf_bundle as okf
from server.memory.domain import okf_evidence as okf_ev
from server.memory.domain import okf_lint
from server.memory.domain.procedural_contract import RETYPE_TAG
from server.memory.domain.record_kinds import is_reserved
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

# Its clients declare no session protection: it needs a deployment without the mirror
# latch, and runs before any mirror is made (`_session_protection`).
pytestmark = pytest.mark.undeclared

SRC_ORG, DST_ORG = unique_org("okfsrc"), unique_org("okfdst")
ROOT = Path(__file__).resolve().parents[2]


def _op(url: str, token: str, org: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The op's answer; with token '' the call goes without one."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = httpx.post(f"{url}/v1/{op}", json={"org": org, **body}, headers=headers)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _loom(url: str, token: str, *argv: str, rc: int = 0, home: Path | None = None) -> str:
    """The command's output; with token '' it runs with no token, from `home`, which
    holds no saved one."""
    env = {**os.environ, "LOOM_ENV_FILE": ""}
    if not token:
        assert home is not None, "a run without a token needs a home of its own"
        for name in (
            "LOOM_API_KEY",
            "LOOM_API_KEY_FILE",
            "LOOM_CONFIG_FILE",
            "LOOM_PROFILE",
            "LOOM_CLIENT_ID",
            "LOOM_WORKLOAD_TOKEN",
            "LOOM_WORKLOAD_TOKEN_FILE",
        ):
            env.pop(name, None)
        env["HOME"] = str(home)
    p = subprocess.run(
        [sys.executable, "-m", "server.cli", *argv, "--server-url", url]
        + (["--token", token] if token else []),
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert p.returncode == rc, p.stdout + p.stderr
    return p.stdout + p.stderr


def _versions(url: str, token: str, ns: str, key: str) -> int:
    rows = _op(
        url,
        token,
        DST_ORG,
        "memory.history",
        {"namespace": ns, "agent": "okf-sync", "memory_key": key},
    )["rows"]
    return len(rows)


def _audit_rows(ch_client: Any, ns: str) -> int:
    # An op's audit row lands after its call answers. A server holds it in the table's
    # async insert queue, flushed here. Loom Lite inserts it in a task the call starts and
    # makes the flush a no-op: the reads between a sync and its count give that task time.
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    res = ch_client.query(
        "SELECT count() FROM loom.audit_log WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": DST_ORG, "ns": ns},
    )
    return int(res.result_rows[0][0])


def test_reimport_writes_nothing_and_prune_removes_deleted_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    ns = f"okf-{uuid.uuid4().hex[:6]}"
    url = control_plane_url
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    reader = mint_test_token(org=SRC_ORG, namespaces=[ns], roles=["viewer"], subject="reader")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    bot = mint_test_token(org=DST_ORG, namespaces=[ns], subject="other-bot")
    keys = [f"lesson-{i}" for i in range(3)]
    for k in keys:
        _op(
            url,
            seed,
            SRC_ORG,
            "memory.set",
            {
                "namespace": ns,
                "agent": "writer-a",
                "memory_key": k,
                "memory_type": "semantic",
                "value": f"{k}: the test fails when the part count passes {len(k) * 100}.",
                "wait_for_verdict": True,
                "tags": ["lesson"],
                "entities": ["MergeTree"],
                # Compared through memory.bulk_get rather than memory.list.
                "valid_to": "2030-01-01T00:00:00",
                "source_class": "derived",
            },
        )
    _op(
        url,
        seed,
        SRC_ORG,
        "memory.link",
        {"namespace": ns, "from_key": keys[0], "to_key": keys[1], "relation": "supports"},
    )
    # A high row stays on the source side.
    _op(
        url,
        seed,
        SRC_ORG,
        "memory.set",
        {
            "namespace": ns,
            "agent": "writer-a",
            "memory_key": "secret",
            "value": "s3cret",
            "sensitivity": "high",
        },
    )
    # Rows other writers put in the copy's namespace: prune must leave them, including one
    # written under the import's own agent name with an okf-looking trace.
    _op(
        url,
        writer,
        DST_ORG,
        "memory.set",
        {"namespace": ns, "agent": "bot", "memory_key": "bot-note", "value": "kept"},
    )
    _op(
        url,
        bot,
        DST_ORG,
        "memory.set",
        {
            "namespace": ns,
            "agent": "okf-sync",
            "memory_key": "bot-as-sync",
            "value": "kept too",
            "source_trace": "okf:bot.md",
        },
    )

    def sync(run: int, *flags: str) -> str:
        # A fresh directory each run, as the scheduled job's emptyDir gives it.
        bundle = tmp_path / str(run)
        _loom(
            url,
            reader,
            "export",
            "--org",
            SRC_ORG,
            "--namespace",
            ns,
            "--no-evidence",
            "--out",
            str(bundle),
        )
        return _loom(
            url,
            writer,
            "import",
            str(bundle),
            "--org",
            DST_ORG,
            "--namespace",
            ns,
            "--agent",
            "okf-sync",
            *flags,
        )

    def get(agent: str, key: str) -> dict[str, Any]:
        return _op(
            url, writer, DST_ORG, "memory.get", {"namespace": ns, "agent": agent, "memory_key": key}
        )

    first = sync(1)
    assert "3 written, 0 unchanged, 0 failed" in first
    assert not get("okf-sync", "secret")["found"]
    copied = get("okf-sync", keys[0])
    assert str(copied["valid_to"]).startswith("2030-01-01")
    assert copied["source_class"] == "derived"
    versions = {k: _versions(url, writer, ns, k) for k in keys}
    audit = _audit_rows(ch_client, ns)

    second = sync(2)
    assert "0 written, 3 unchanged, 0 failed" in second
    assert "0 typed edges linked (1 unchanged)" in second
    assert {k: _versions(url, writer, ns, k) for k in keys} == versions
    assert _audit_rows(ch_client, ns) == audit

    _op(
        url,
        seed,
        SRC_ORG,
        "memory.delete",
        {"namespace": ns, "agent": "writer-a", "memory_key": keys[2]},
    )
    third = sync(3, "--prune")
    assert "0 written, 2 unchanged, 0 failed" in third
    assert "1 pruned (1 kept: written by another writer under this --agent" in third

    assert not get("okf-sync", keys[2])["found"]
    assert get("okf-sync", keys[0])["found"]
    assert get("bot", "bot-note")["found"]
    assert get("okf-sync", "bot-as-sync")["found"]
    # The prune withdrew the copy and refused no text: a restore brings it back.
    restored = _op(
        url,
        writer,
        DST_ORG,
        "memory.restore",
        {"namespace": ns, "agent": "okf-sync", "memory_key": keys[2]},
    )
    assert (restored["restored"], restored["from_status"]) == (True, "tombstoned")
    back = get("okf-sync", keys[2])
    assert back["found"] and back["value"].startswith(f"{keys[2]}: the test fails")


def test_an_export_of_a_source_that_holds_a_rejected_row_is_complete_and_drives_the_prune(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A row is rejected at the source after it was copied. The next export is marked
    complete and removes that row's file, and `--prune` deletes its copy; with the rejected
    row still in the source, the export after a delete removes the deleted row's file and
    `--prune` deletes that copy too."""
    url = control_plane_url
    ns = f"okf-rej-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    reader = mint_test_token(org=SRC_ORG, namespaces=[ns], roles=["viewer"], subject="reader")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    values = {
        "rejected": "The staging cluster of the billing service is rebuilt every Sunday night.",
        "deleted": "The runbook for a full disk on the queue hosts is kept in the wiki.",
        "stays": "The release branch of the mobile client is cut on the first Tuesday.",
    }
    source = {"namespace": ns, "agent": "writer-a"}
    for key, value in values.items():
        body = {**source, "memory_key": key, "value": value}
        _op(url, seed, SRC_ORG, "memory.set", {**body, "memory_type": "semantic"})
    # One directory for every run, as a git checkout exported into again: a complete export
    # removes the files of the rows that left.
    bundle = tmp_path / "bundle"

    def sync() -> tuple[str, str]:
        exp = ["export", "--org", SRC_ORG, "--namespace", ns, "--no-evidence"]
        exported = _loom(url, reader, *exp, "--out", str(bundle))
        imp = ["import", str(bundle), "--org", DST_ORG, "--namespace", ns]
        return exported, _loom(url, writer, *imp, "--agent", "okf-sync", "--prune")

    def marked_complete() -> bool:
        return okf_lint.generation_pointer(okf_lint.read_bundle(bundle)).get("complete") is True

    def concept_files() -> list[str]:
        return sorted(p.stem for p in (bundle / "semantic").glob("*.md") if p.stem != "index")

    def copy(key: str) -> dict[str, Any]:
        who = {"namespace": ns, "agent": "okf-sync", "memory_key": key}
        return _op(url, writer, DST_ORG, "memory.get", who)

    exported, imported = sync()
    assert marked_complete() and "0 removed)" in exported
    assert "3 written, 0 unchanged, 0 failed (" in imported

    wrong = {**source, "memory_key": "rejected", "rejection_reason": "wrong"}
    _op(url, seed, SRC_ORG, "memory.reject", wrong)
    at_source = _op(url, seed, SRC_ORG, "memory.get", {**source, "memory_key": "rejected"})
    assert at_source["status"] == "rejected"
    exported, imported = sync()
    assert "not marked complete" not in exported, exported
    assert marked_complete() and "1 removed)" in exported
    assert concept_files() == ["deleted", "stays"]
    assert "0 written, 2 unchanged, 0 failed (" in imported
    assert ", 1 pruned, " in imported and "prune skipped" not in imported
    assert not copy("rejected")["found"]

    gone = _op(url, seed, SRC_ORG, "memory.delete", {**source, "memory_key": "deleted"})
    assert gone["tombstoned"]
    exported, imported = sync()
    assert "not marked complete" not in exported, exported
    assert marked_complete() and "1 removed)" in exported
    assert concept_files() == ["stays"]
    assert "0 written, 1 unchanged, 0 failed (" in imported
    assert ", 1 pruned, " in imported and "prune skipped" not in imported
    assert not copy("deleted")["found"]
    assert copy("stays")["value"] == values["stays"]


def _links(url: str, token: str, ns: str, **asked: Any) -> list[tuple[str, str, str]]:
    """The target's live links as `(from_key, to_key, explanation)`: every author's, each
    once, or with `own=True` the ones the token's subject holds a row of."""
    page = _op(
        url, token, DST_ORG, "memory.export_evidence", {"namespace": ns, "kind": "edges"} | asked
    )
    assert not page["has_more"] and page["own"] is bool(asked.get("own"))
    assert {e["relation"] for e in page["edges"]} <= {"supports"}
    return [(e["from_key"], e["to_key"], e["explanation"]) for e in page["edges"]]


def _link_rows(ch_client: Any, ns: str) -> list[tuple[str, str, str, bool, Any]]:
    """Each author's row of the target's links as stored: `(from_key, to_key, author,
    live, created_at)`. A write of a row, a tombstone included, moves its `created_at`."""
    res = ch_client.query(
        "SELECT from_key, to_key, author, tombstoned_at IS NULL, created_at "
        "FROM loom.operator_edges FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "ORDER BY from_key, to_key, author",
        parameters={"org": DST_ORG, "ns": ns},
    )
    return [(f, t, author, bool(live), at) for f, t, author, live, at in res.result_rows]


def test_prune_retracts_its_own_row_of_a_link_that_left_the_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """Two links are removed at the source after the first copy. The next pruning import
    retracts its own row of each: the one only the import held is gone from the target,
    and the one another author also holds there stays live on that author's row. A link
    the import's token made by hand, and one it wrote between rows of another agent, stay.
    A dry run before it and a run after it write nothing."""
    ns = f"okf-{uuid.uuid4().hex[:6]}"
    url = control_plane_url
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    reader = mint_test_token(org=SRC_ORG, namespaces=[ns], roles=["viewer"], subject="reader")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    bot = mint_test_token(org=DST_ORG, namespaces=[ns], subject="other-bot")
    keys = ["alert", "cause", "fix", "owner"]
    for k in keys:
        row = {"agent": "writer-a", "memory_key": k, "memory_type": "semantic"}
        _op(url, seed, SRC_ORG, "memory.set", {"namespace": ns, **row, "value": f"The {k}."})

    def link(token: str, org: str, from_key: str, to_key: str, **more: Any) -> None:
        edge = {"from_key": from_key, "to_key": to_key, "relation": "supports"}
        _op(url, token, org, "memory.link", {"namespace": ns, **edge, **more})

    for from_key, to_key in (("alert", "cause"), ("alert", "fix"), ("cause", "fix")):
        link(seed, SRC_ORG, from_key, to_key)

    def export(run: int) -> str:
        bundle = tmp_path / str(run)
        _loom(url, reader, "export", "--org", SRC_ORG, "--namespace", ns, "--out", str(bundle))
        return str(bundle)

    def imp(bundle: str, *flags: str) -> str:
        to = ["--org", DST_ORG, "--namespace", ns, "--agent", "okf-sync"]
        return _loom(url, writer, "import", bundle, *to, *flags)

    assert "3 typed edges linked" in imp(export(1), "--prune")
    by_import = [
        ("alert", "cause", "okf bundle: semantic/alert.md"),
        ("alert", "fix", "okf bundle: semantic/alert.md"),
        ("cause", "fix", "okf bundle: semantic/cause.md"),
    ]
    assert _links(url, writer, ns) == by_import

    # Another author holds one of the links too; the import's token makes one by hand and
    # writes one between rows of another agent, marked as an import of another bundle
    # under that agent would mark it.
    link(bot, DST_ORG, "alert", "fix", explanation="the bot checked it")
    link(writer, DST_ORG, "cause", "owner", explanation="made by hand")
    for k in ("bot-note", "bot-plan"):
        row = {"agent": "bot", "memory_key": k, "value": f"The {k}."}
        _op(url, writer, DST_ORG, "memory.set", {"namespace": ns, **row})
    link(writer, DST_ORG, "bot-note", "bot-plan", explanation="okf bundle: semantic/bot-note.md")
    others = [
        ("bot-note", "bot-plan", "okf bundle: semantic/bot-note.md"),
        ("cause", "owner", "made by hand"),
    ]
    kept = sorted([by_import[2], *others])

    for from_key, to_key in (("alert", "cause"), ("alert", "fix")):
        link(seed, SRC_ORG, from_key, to_key, tombstone=True)
    bundle = export(2)
    stored = (_audit_rows(ch_client, ns), _link_rows(ch_client, ns))
    dry = imp(bundle, "--prune", "--dry-run")
    assert "  would retract alert supports cause\n  would retract alert supports fix\n" in dry
    assert "2 typed edges would be retracted (1 kept: an end is not in the bundle and was" in dry
    assert (_audit_rows(ch_client, ns), _link_rows(ch_client, ns)) == stored
    assert _links(url, writer, ns, own=True) == sorted(by_import + others)

    pruned = imp(bundle, "--prune")
    assert "0 written, 4 unchanged, 0 failed" in pruned
    assert (
        "0 pruned, 2 typed edges retracted (1 kept: an end is not in the bundle and was" in pruned
    )
    assert _links(url, writer, ns, own=True) == kept
    assert _links(url, bot, ns, own=True) == [("alert", "fix", "the bot checked it")]
    assert _links(url, writer, ns) == sorted([("alert", "fix", "the bot checked it"), *kept])
    # The import's token retracted its own two rows, one audit row each, and no other row
    # was written: the other author's row of the second link is live as it was.
    audit, rows = _audit_rows(ch_client, ns), _link_rows(ch_client, ns)
    gone = [("alert", "cause", "okf-sync-writer"), ("alert", "fix", "okf-sync-writer")]
    assert audit == stored[0] + 2
    assert [row[:3] for row in rows if not row[3]] == gone
    assert [row for row in rows if row[3]] == [row for row in stored[1] if row[:3] not in gone]
    assert ("alert", "fix", "other-bot", True) in [row[:4] for row in rows]

    again = imp(export(3), "--prune")
    assert "0 written, 4 unchanged, 0 failed" in again
    assert "0 pruned, 0 typed edges retracted (1 kept: an end is not in the bundle and was" in again
    assert (_audit_rows(ch_client, ns), _link_rows(ch_client, ns)) == (audit, rows)


def test_every_namespace_comes_back_under_the_identity_it_was_exported_with(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """`loom export` of every namespace into one folder, then `loom import` of it into
    another org: each namespace lands under its own name, registered by its first write,
    and each row under its writer's agent, user and session; a second import writes no
    version."""
    url = control_plane_url
    src_org, dst_org = unique_org("okfallsrc"), unique_org("okfalldst")
    work, home = (f"okf-{name}-{uuid.uuid4().hex[:6]}" for name in ("work", "home"))
    seed = mint_test_token(org=src_org, namespaces=[work, home], subject="seeder")
    reader = mint_test_token(org=src_org, namespaces=[work, home], roles=["viewer"], subject="rd")
    writer = mint_test_token(org=dst_org, namespaces=[work, home], subject="restorer")
    rows = {
        (work, "claude", "alice", "s1", "deploy-window"): "Deploys run Tuesday and Thursday.",
        (home, "codex", "-", "-", "lint-rule"): "Run the linter before every push.",
    }
    for (ns, agent, user_id, session_id, key), value in rows.items():
        identity = {"agent": agent, "user_id": user_id, "session_id": session_id}
        body = {"namespace": ns, **identity, "memory_key": key, "value": value}
        _op(url, seed, src_org, "memory.set", {**body, "memory_type": "semantic"})

    repo = tmp_path / "repo"
    _loom(url, reader, "export", "--org", src_org, "--out", str(repo))
    assert sorted(p.name for p in repo.iterdir()) == sorted([work, home])
    _loom(url, writer, "import", str(repo), "--org", dst_org)

    def stored(ns: str, agent: str, user_id: str, session_id: str, key: str) -> dict[str, Any]:
        identity = {"agent": agent, "user_id": user_id, "session_id": session_id}
        return _op(
            url, writer, dst_org, "memory.get", {"namespace": ns, **identity, "memory_key": key}
        )

    def versions(ns: str, agent: str, user_id: str, session_id: str, key: str) -> int:
        identity = {"agent": agent, "user_id": user_id, "session_id": session_id}
        body = {"namespace": ns, **identity, "memory_key": key}
        return len(_op(url, writer, dst_org, "memory.history", body)["rows"])

    for (ns, agent, user_id, session_id, key), value in rows.items():
        got = stored(ns, agent, user_id, session_id, key)
        identity = (got["agent"], got["user_id"], got["session_id"])
        assert (got["value"], *identity, got["source_class"]) == (
            value,
            agent,
            user_id,
            session_id,
            "imported",
        )
    before = {row: versions(*row) for row in rows}
    assert all(before.values())
    assert "0 written" in _loom(url, writer, "import", str(repo), "--org", dst_org)
    assert {row: versions(*row) for row in rows} == before


def test_pins_and_files_reach_the_other_namespace(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A pinned row with a file its text does not name, and another agent's older row of
    the same key, which the pin refuses once it is in: a copy into an empty namespace holds
    both as they were and serves the first for its file; a second import writes nothing."""
    url, org = control_plane_url, unique_org("okfpins")
    src, dst = (f"okf-{name}-{uuid.uuid4().hex[:6]}" for name in ("pins", "pins-copy"))
    token = mint_test_token(org=org, namespaces=[src, dst], subject="copier")
    key, path = "retry-rule", "src/retry.py"
    rows: dict[str, tuple[str, bool, list[str]]] = {
        "codex": ("The retry queue drains in ten minutes.", False, []),
        "claude": ("Never raise the attempts above 3.", True, [path]),
    }
    for agent, (value, pinned, files) in rows.items():
        row = {"agent": agent, "memory_key": key, "value": value, "pinned": pinned, "files": files}
        _op(url, token, org, "memory.set", {"namespace": src, **row})

    bundle = str(tmp_path / "bundle")
    _loom(url, token, "export", "--org", org, "--namespace", src, "--out", bundle)
    to = ["--org", org, "--namespace", dst]
    assert "2 written, 0 unchanged, 0 failed" in _loom(url, token, "import", bundle, *to)
    for agent, row_was in rows.items():
        body = {"namespace": dst, "agent": agent, "memory_key": key}
        got = _op(url, token, org, "memory.get", body)
        assert (got["value"], got["pinned"], got.get("files", [])) == row_was
    about = _op(url, token, org, "memory.for_file", {"namespace": dst, "path": path})["hits"]
    assert [(h["agent"], h["pinned"], h["matched_files"]) for h in about] == [
        ("claude", True, [path])
    ]
    assert "0 written, 2 unchanged, 0 failed" in _loom(url, token, "import", bundle, *to)


def test_a_second_import_leaves_a_copy_that_names_a_source_as_it_is(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """A row that names a source resource (`source_resource_id`, `sources:` in its file) is
    copied to another tenant beside a row that names none. The copy holds the source, and
    the second and third imports write nothing: each copy keeps its version, its one stored
    version and its `reinforcement_count`. Once the source row names another resource, the
    next import writes that copy alone, and the import after it writes nothing. Once the
    source row names none, the next import writes that copy alone, which then holds no
    source, and the import after it writes nothing."""
    url = control_plane_url
    ns = f"okf-source-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    values = {
        "plain": "The billing export runs once a day, after the ledger closes.",
        "sourced": "The cache for the search service is flushed after each deploy.",
    }

    def at_source(key: str, **named: str) -> None:
        row = {"namespace": ns, "agent": "writer-a", "memory_key": key, "value": values[key]}
        _op(url, seed, SRC_ORG, "memory.set", {**row, "memory_type": "semantic", **named})

    def sync(run: int) -> str:
        bundle = tmp_path / str(run)
        exp = ["export", "--org", SRC_ORG, "--namespace", ns, "--no-evidence"]
        _loom(url, seed, *exp, "--out", str(bundle))
        imp = ["import", str(bundle), "--org", DST_ORG, "--namespace", ns]
        return _loom(url, writer, *imp, "--agent", "okf-sync")

    def copies() -> dict[str, tuple[int, int, str, int]]:
        """Each copy as ClickHouse holds it (its version, `reinforcement_count` and
        source) and how many versions the target holds of it."""
        rows = ch_client.query(
            "SELECT memory_key, version, reinforcement_count, source_resource_id"
            " FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
            " AND agent = 'okf-sync' ORDER BY memory_key",
            parameters={"org": DST_ORG, "ns": ns},
        ).result_rows
        return {
            str(key): (int(version), int(count), str(source), _versions(url, writer, ns, str(key)))
            for key, version, count, source in rows
        }

    at_source("plain")
    at_source("sourced", source_resource_id="runbook/cache-flush.md")
    assert "2 written, 0 unchanged, 0 failed (" in sync(1)
    first = copies()
    assert {key: held[1:] for key, held in first.items()} == {
        "plain": (1, "", 1),
        "sourced": (1, "runbook/cache-flush.md", 1),
    }
    for run in (2, 3):
        assert "0 written, 2 unchanged, 0 failed (" in sync(run)
        assert copies() == first

    at_source("sourced", source_resource_id="runbook/deploy.md")
    assert "1 written, 1 unchanged, 0 failed (" in sync(4)
    moved = copies()
    assert moved["plain"] == first["plain"]
    assert moved["sourced"][2:] == ("runbook/deploy.md", 2)
    assert "0 written, 2 unchanged, 0 failed (" in sync(5)
    assert copies() == moved

    at_source("sourced")
    assert "1 written, 1 unchanged, 0 failed (" in sync(6)
    cleared = copies()
    assert cleared["plain"] == first["plain"]
    assert cleared["sourced"][2:] == ("", 3)
    assert "0 written, 2 unchanged, 0 failed (" in sync(7)
    assert copies() == cleared


def test_a_pin_reaches_the_copy_beside_its_duplicates(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A pinned row and two duplicates of it whose files sort before its own, one with its
    text and one in other words: the copy holds the pinned row, live and pinned, and each
    run counts the duplicates as merged, whether the target folds or refuses them. A target
    where another writer holds the text in other words stores the pinned row as a duplicate
    of theirs, and each run says that its pin guards nothing."""
    url, org = control_plane_url, unique_org("okfdups")
    names = ("dups", "dups-copy", "dups-held")
    src, dst, held = (f"okf-{name}-{uuid.uuid4().hex[:6]}" for name in names)
    token = mint_test_token(org=org, namespaces=[src, dst, held], subject="copier")
    # Long enough, under keys close enough, that a word left out is still a duplicate.
    rule = (
        "Never raise the retry attempts of the upload queue above 3: the provider blocks the "
        "account for an hour, and every tenant behind it waits until the block ends."
    )
    reworded = rule.replace("raise the retry", "raise retry")
    pinned = {"agent": "claude", "memory_key": "rules/retry-limit"}
    fact = {"namespace": src, **pinned, "value": rule}
    # Waiting stores its search document before the duplicates' checks read the documents.
    _op(url, token, org, "memory.set", {**fact, "wait_for_verdict": True})
    for key, value in (("notes/retry-limit", rule), ("chats/retry-limit", reworded)):
        row = {"agent": "claude", "memory_key": key, "value": value, "run_id": "another-run"}
        stored = _op(
            url, token, org, "memory.set", {"namespace": src, **row, "wait_for_verdict": True}
        )
        assert stored["status"] == "duplicate"
    _op(url, token, org, "memory.pin", fact)

    bundle = str(tmp_path / "bundle")
    _loom(url, token, "export", "--org", org, "--namespace", src, "--out", bundle)
    to = ["--org", org, "--namespace", dst]
    for written, unchanged in ((1, 0), (0, 1)):
        ran = _loom(url, token, "import", bundle, *to)
        assert f"{written} written, {unchanged} unchanged, 0 failed, 2 merged into" in ran
        got = _op(url, token, org, "memory.get", {"namespace": dst, **pinned})
        assert (got["value"], got["pinned"], got["status"]) == (rule, True, "active")

    theirs = {"agent": "codex", "memory_key": "talks/retry-limit", "value": reworded}
    _op(url, token, org, "memory.set", {"namespace": held, **theirs, "wait_for_verdict": True})
    idle = "rules-retry-limit.md: stored as a duplicate of another memory; its pin guards nothing"
    for _run in (1, 2):
        ran = _loom(url, token, "import", bundle, "--org", org, "--namespace", held)
        assert "0 failed" in ran and idle in ran


def test_a_text_two_users_hold_is_copied_with_its_pin(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A shared pinned rule that a user's own row restates, a shared fact that a user pinned
    as their own, and a rule pinned both as shared and as a user's own. A copy that keeps
    each row's writer holds the six rows with their pins, and a second import writes nothing.
    A copy under one agent folds each text into one row, a pinned one."""
    url, org = control_plane_url, unique_org("okftwo")
    names = ("two", "two-copy", "two-merged")
    src, dst, merged = (f"okf-{name}-{uuid.uuid4().hex[:6]}" for name in names)
    token = mint_test_token(org=org, namespaces=[src, dst, merged], subject="copier")
    rule = "Never raise the retry attempts of the upload queue above 3."
    fact = "The staging cluster restarts every Monday morning."
    both = "Billing deploys need two approvals from finance."
    rows = [  # (user_id, memory_key, value, pinned)
        ("-", "rules/retry-limit", rule, True),
        ("alice", "notes/retry-limit", rule, False),
        ("-", "facts/staging", fact, False),
        ("alice", "notes/staging", fact, True),
        ("-", "rules/billing", both, True),
        ("alice", "notes/billing", both, True),
    ]
    for user, key, value, pinned in rows:
        row = {"agent": "claude", "user_id": user, "memory_key": key, "value": value}
        row |= {"namespace": src, "pinned": pinned, "wait_for_verdict": True}
        _op(url, token, org, "memory.set", row)

    bundle = str(tmp_path / "bundle")
    _loom(url, token, "export", "--org", org, "--namespace", src, "--out", bundle)
    to = ["--org", org, "--namespace", dst]
    assert "6 written, 0 unchanged, 0 failed" in _loom(url, token, "import", bundle, *to)
    for user, key, value, pinned in rows:
        body = {"namespace": dst, "agent": "claude", "user_id": user, "memory_key": key}
        got = _op(url, token, org, "memory.get", body)
        assert (got["value"], got["pinned"], got["status"]) == (value, pinned, "active")
    assert "0 written, 6 unchanged, 0 failed" in _loom(url, token, "import", bundle, *to)

    ran = _loom(
        url, token, "import", bundle, "--org", org, "--namespace", merged, "--agent", "sync"
    )
    assert "3 written, 0 unchanged, 0 failed, 3 merged into another key" in ran
    held = _op(url, token, org, "memory.list", {"namespace": merged, "agent": "sync"})["entries"]
    assert {(r["memory_key"], r["pinned"]) for r in held} == {
        ("rules/retry-limit", True),
        ("notes/staging", True),
        ("notes/billing", True),
    }


def test_a_merge_made_by_an_import_reinforces_its_row_once(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """The target holds two rows of its own. The bundle holds the first row's text and the
    second's in another case and punctuation, each under another key, so every import
    sends both concepts and the target merges both. Three imports leave one `evidence`
    event of the import's agent on each row, while a writer of the target that says the
    first row's text again after each import reinforces it every time."""
    url = control_plane_url
    ns = f"okf-once-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    local = mint_test_token(org=DST_ORG, namespaces=[ns], subject="local-writer")
    exact = "The billing export runs once a day, after the ledger closes."
    near = "The cache for the search service is flushed after each deploy."
    reworded = "the cache for the search service is flushed, after each deploy"
    held: dict[str, str] = {}
    for key, value in (("rules/billing-export", exact), ("rules/cache-flush", near)):
        row = {"namespace": ns, "agent": "local", "memory_key": key, "value": value}
        # Waiting stores its search document before the import's checks read the documents.
        row["wait_for_verdict"] = True
        held[key] = str(_op(url, local, DST_ORG, "memory.set", row)["memory_id"])
    billing, cache = held["rules/billing-export"], held["rules/cache-flush"]
    for key, value in (("notes/billing-export", exact), ("notes/cache-flush", reworded)):
        row = {"namespace": ns, "agent": "writer-a", "memory_key": key, "value": value}
        _op(url, seed, SRC_ORG, "memory.set", row)
    bundle = str(tmp_path / "bundle")
    exp = ["export", "--org", SRC_ORG, "--namespace", ns, "--no-evidence"]
    _loom(url, seed, *exp, "--out", bundle)

    def evidence() -> dict[tuple[str, str], int]:
        """The `evidence` events the target holds, per (row, agent)."""
        rows = ch_client.query(
            "SELECT toString(memory_id), agent, sum(event_count) FROM loom.memory_usage_events"
            " WHERE org = {org:String} AND namespace = {ns:String} AND event_type = 'evidence'"
            " GROUP BY memory_id, agent",
            parameters={"org": DST_ORG, "ns": ns},
        ).result_rows
        return {(str(mid), str(agent)): int(n) for mid, agent, n in rows}

    imp = ["import", bundle, "--org", DST_ORG, "--namespace", ns, "--agent", "okf-sync"]
    # A key that names the row's subject: a memory is embedded as its text with its key, and
    # the conflict check finds the row to merge into by that vector. A key that shares nothing
    # with the row's can put the test embedder's vector too far from it, and the write is
    # then stored.
    said = {
        "namespace": ns,
        "agent": "local",
        "memory_key": "reviews/billing-export",
        "value": exact,
        "wait_for_verdict": True,
    }
    for run in (1, 2, 3):
        ran = _loom(url, writer, *imp)
        assert "0 written, 0 unchanged, 0 failed, 2 merged into another key" in ran
        # The server buffers a usage event before it stores it. This write's event is
        # recorded after the import's, so once it is stored the import's are too.
        assert _op(url, local, DST_ORG, "memory.set", said)["conflict_verdict"] == "merge"
        wait_until(
            lambda run=run: evidence().get((billing, "local")) == run,
            description=f"the target's own restatement {run} to be stored",
        )
        assert evidence() == {
            (billing, "okf-sync"): 1,
            (cache, "okf-sync"): 1,
            (billing, "local"): run,
        }


def test_a_conflict_settled_at_the_source_fails_no_copy_and_carries_no_retired_pin(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A pinned row and an unpinned one in conflict with it, copied, then settled at the
    source for the unpinned one. The copy's pin refuses the new tags of the row that won,
    whose text is there already, and the run still exits 0. A first copy made after the
    decision holds the retired row without its pin."""
    url, org = control_plane_url, unique_org("okfsettled")
    src, dst, later = (f"okf-{name}-{uuid.uuid4().hex[:6]}" for name in ("open", "copy", "later"))
    token = mint_test_token(org=org, namespaces=[src, dst, later], subject="copier")
    admin = mint_test_token(org=org, namespaces=[src], roles=["admin"], subject="reviewer")
    rule = (
        "Never raise the retry attempts of the upload queue above {}, whatever the provider says."
    )
    pinned, won = "rules/retry-limit", "notes/retry-limit"
    ids: dict[str, str] = {}
    for key, value in ((pinned, rule.format(3)), (won, rule.format(5))):
        row = {"namespace": src, "agent": "claude", "memory_key": key, "value": value}
        row["wait_for_verdict"] = True
        ids[key] = _op(url, token, org, "memory.set", row)["memory_id"]
    held = {"namespace": src, "agent": "claude", "memory_key": pinned, "value": rule.format(3)}
    _op(url, token, org, "memory.pin", held)

    def copied(bundle: str, ns: str) -> tuple[str, dict[str, bool]]:
        out = str(tmp_path / bundle)
        _loom(url, token, "export", "--org", org, "--namespace", src, "--out", out)
        ran = _loom(url, token, "import", out, "--org", org, "--namespace", ns)
        pins = {}
        for key in ids:
            at = {"namespace": ns, "agent": "claude", "memory_key": key}
            pins[key] = _op(url, token, org, "memory.get", at)["pinned"]
        return ran, pins

    ran, pins = copied("open", dst)
    assert "2 written, 0 unchanged, 0 failed" in ran
    assert pins == {pinned: True, won: False}
    settled = {"namespace": src, "memory_id": ids[won], "decision": "revise"}
    assert _op(url, admin, org, "conflicts.resolve", settled)["resolved"]

    ran, pins = copied("settled", dst)
    assert "skipped semantic/notes-retry-limit.md: a pinned memory refuses" in ran
    assert "1 written, 1 unchanged, 0 failed" in ran
    assert pins == {pinned: True, won: False}  # an import never takes a pin away
    ran, pins = copied("settled", later)
    assert "2 written, 0 unchanged, 0 failed" in ran
    assert pins == {pinned: False, won: False}


def test_a_bundle_coming_home_writes_only_the_edit_and_leaves_a_later_revision(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """`loom export` of a namespace, then `loom import` of it back into that namespace with
    no --agent: an unedited round trip writes no version, an edited file rewrites its row
    under its writer, and a row revised after the export is left alone (exit 1)."""
    url = control_plane_url
    org, ns = unique_org("okfhome"), f"okf-home-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[ns], subject="homer")
    identity = {"namespace": ns, "agent": "claude", "user_id": "alice"}
    keys = ("kept", "edited", "revised")
    for key in keys:
        body = {**identity, "memory_key": key, "value": f"{key} holds", "memory_type": "semantic"}
        _op(url, token, org, "memory.set", body)

    def row(key: str) -> dict[str, Any]:
        return _op(url, token, org, "memory.get", {**identity, "memory_key": key})

    def versions(key: str) -> int:
        return len(_op(url, token, org, "memory.history", {**identity, "memory_key": key})["rows"])

    repo = tmp_path / "repo"
    _loom(url, token, "export", "--org", org, "--namespace", ns, "--out", str(repo))
    before = {key: versions(key) for key in keys}
    assert all(before.values())
    assert "0 written" in _loom(url, token, "import", str(repo), "--org", org, "--namespace", ns)
    assert {key: versions(key) for key in keys} == before

    time.sleep(1.1)  # updated_at holds whole seconds: the revision lands in a later one
    _op(
        url,
        token,
        org,
        "memory.set",
        {**identity, "memory_key": "revised", "value": "revised again"},
    )
    edited = repo / "semantic" / "edited.md"
    edited.write_text(edited.read_text().replace("edited holds", "edited holds twice"))
    out = _loom(url, token, "import", str(repo), "--org", org, "--namespace", ns, rc=1)
    assert "semantic/revised.md: changed in Loom since the export" in out
    assert row("revised")["value"] == "revised again"
    got = row("edited")
    written = (got["value"], got["agent"], got["user_id"], got["session_id"])
    assert written == ("edited holds twice", "claude", "alice", "-")
    assert (got["source_class"], got["source_trace"]) == ("imported", "okf:semantic/edited.md")
    assert versions("kept") == before["kept"]


def test_a_copy_deleted_at_the_target_is_refused_and_a_rejected_one_stays_rejected(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A writer of the target deletes one copy and marks another wrong (`memory.reject`).
    Each later import of the unchanged source exits 0, names both files, counts each
    apart from the failed and writes no row for either: the rejected copy keeps its
    status and its version. Once its content changes at the source, the next import
    writes it over the rejected copy, which is served again."""
    url = control_plane_url
    ns = f"okf-del-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    values = {
        "deleted": "The rota for the payments on-call changes every Monday morning.",
        "rejected": "The cache for the search service is flushed after each deploy.",
        "stays": "The backup of the orders database is taken at midnight.",
    }
    for key, value in values.items():
        body = {"namespace": ns, "agent": "writer-a", "memory_key": key, "value": value}
        _op(url, seed, SRC_ORG, "memory.set", {**body, "memory_type": "semantic"})

    def sync(run: int) -> str:
        bundle = tmp_path / str(run)
        exp = ["export", "--org", SRC_ORG, "--namespace", ns, "--no-evidence"]
        _loom(url, seed, *exp, "--out", str(bundle))
        imp = ["import", str(bundle), "--org", DST_ORG, "--namespace", ns]
        return _loom(url, writer, *imp, "--agent", "okf-sync", "--prune")

    def copy(key: str) -> dict[str, Any]:
        return _op(url, writer, DST_ORG, "memory.get", {**who, "memory_key": key})

    who = {"namespace": ns, "agent": "okf-sync"}
    assert "3 written, 0 unchanged, 0 failed (" in sync(1)
    gone = _op(url, writer, DST_ORG, "memory.delete", {**who, "memory_key": "deleted"})
    assert gone["tombstoned"]
    wrong = {**who, "memory_key": "rejected", "rejection_reason": "wrong"}
    _op(url, writer, DST_ORG, "memory.reject", wrong)
    marked = copy("rejected")
    assert marked["status"] == "rejected"

    named = "skipped semantic/deleted.md: refused by a previous deletion"
    stands = "skipped semantic/rejected.md: rejected at the target"
    apart = "0 failed, 1 refused by a previous deletion, 1 rejected at the target ("
    for run in (2, 3):
        again = sync(run)
        assert named in again and stands in again
        assert f"0 written, 1 unchanged, {apart}" in again
        assert not copy("deleted")["found"]
        kept = copy("rejected")
        assert (kept["status"], kept["version"]) == ("rejected", marked["version"])

    # The rejection judged the earlier content: the changed one is written over the copy.
    changed = "The cache for the search service is flushed before each deploy."
    body = {"namespace": ns, "agent": "writer-a", "memory_key": "rejected", "value": changed}
    _op(url, seed, SRC_ORG, "memory.set", {**body, "memory_type": "semantic"})
    refused = "0 failed, 1 refused by a previous deletion ("
    fourth = sync(4)
    assert named in fourth and stands not in fourth
    assert f"1 written, 1 unchanged, {refused}" in fourth
    back = copy("rejected")
    assert (back["status"], back["value"]) == ("active", changed)
    assert (back["source_class"], back["source_trace"]) == ("imported", "okf:semantic/rejected.md")
    assert f"0 written, 2 unchanged, {refused}" in sync(5)


def test_a_pruned_copy_is_withdrawn_so_its_text_returns_and_a_renamed_key_is_written(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """The source loses one concept, deletes a second and later renames a third with its
    text unchanged; the writer of the first then states it again. Fails when a prune
    leaves the copy of a key that left the bundle, when a concept that returns with the
    same text is not written and served by the next run or is sent again by the run after
    it, when a renamed concept is not served under its new key by the run that prunes
    its old one, or when a row another agent of the target holds with a pruned copy's key
    and text can no longer be edited."""
    url = control_plane_url
    ns = f"okf-wd-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    values = {
        "returns": "The deploy window for the billing service opens on Tuesday at nine.",
        "own": "The staging cluster for the ledger service runs three replicas.",
        "renamed": "The audit export for the ledger service is written every night.",
        "stays": "The backup of the invoices database is verified each Sunday.",
    }
    src = {"namespace": ns, "agent": "writer-a"}

    def state(key: str, value: str) -> None:
        body = {**src, "memory_key": key, "memory_type": "semantic", "value": value}
        assert _op(url, seed, SRC_ORG, "memory.set", body)["status"] == "active"

    for key, value in values.items():
        state(key, value)
    # A row of the target's own, under another agent, with the key and text of a copy.
    local = {"namespace": ns, "agent": "local", "memory_key": "own"}
    _op(url, writer, DST_ORG, "memory.set", {**local, "value": values["own"]})

    def sync(run: int) -> str:
        bundle = tmp_path / str(run)
        exp = ["export", "--org", SRC_ORG, "--namespace", ns, "--no-evidence"]
        _loom(url, seed, *exp, "--out", str(bundle))
        imp = ["import", str(bundle), "--org", DST_ORG, "--namespace", ns]
        return _loom(url, writer, *imp, "--agent", "okf-sync", "--prune")

    def copy(key: str) -> dict[str, Any]:
        """The import's own row of `key`. memory.get answers another agent's row of the
        key when the agent asked for has none, which is no copy."""
        asked = {"namespace": ns, "agent": "okf-sync", "memory_key": key}
        got = _op(url, writer, DST_ORG, "memory.get", asked)
        return got if got["found"] and got["agent"] == "okf-sync" else {"found": False}

    def served(key: str, value: str) -> None:
        got = copy(key)
        assert (got["found"], got["status"], got["value"]) == (True, "active", value), got
        assert got["source_trace"] == f"okf:semantic/{key}.md", got

    assert "4 written, 0 unchanged, 0 failed (" in sync(1)

    # The first leaves the source with no refusal of its text there, as an expiry leaves
    # it, so its writer can state it again; the second is deleted at the source.
    head = _op(url, seed, SRC_ORG, "memory.get", {**src, "memory_key": "returns"})["version"]
    withdrawn = {**src, "memory_key": "returns", "version": str(head), "withdraw_version": True}
    assert _op(url, seed, SRC_ORG, "memory.delete_version", withdrawn)["tombstoned"]
    assert _op(url, seed, SRC_ORG, "memory.delete", {**src, "memory_key": "own"})["tombstoned"]
    second = sync(2)
    assert "0 written, 2 unchanged, 0 failed (" in second and ", 2 pruned" in second
    assert not copy("returns")["found"] and not copy("own")["found"]

    # The prune refused no text: the target's own row of a pruned copy's text is edited.
    assert _op(url, writer, DST_ORG, "memory.update", {**local, "tags": ["reviewed"]})["updated"]
    assert "reviewed" in _op(url, writer, DST_ORG, "memory.get", local)["tags"]

    state("returns", values["returns"])
    third = sync(3)
    assert "refused by a previous deletion" not in third
    assert "1 written, 2 unchanged, 0 failed (" in third and ", 0 pruned" in third
    served("returns", values["returns"])
    assert "0 written, 3 unchanged, 0 failed (" in sync(4)

    # A rename at the source: the old key's row is tombstoned and the new key holds its text.
    moved = {**src, "from_key": "renamed", "to_key": "renamed-to", "keep_redirect": False}
    _op(url, seed, SRC_ORG, "memory.move", moved)
    fifth = sync(5)
    assert "refused by a previous deletion" not in fifth
    assert "1 written, 2 unchanged, 0 failed (" in fifth and ", 1 pruned" in fifth
    assert not copy("renamed")["found"]
    served("renamed-to", values["renamed"])
    assert "0 written, 3 unchanged, 0 failed (" in sync(6)


def test_a_row_the_target_stores_with_its_own_tags_or_type_is_written_once(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """Records whose state the server owns, and a procedure revised into prose, are copied
    to another tenant. The target drops the state tags from the write and stores the prose
    as `semantic`, so no copy equals what the bundle sends: the second and third imports
    still write nothing and leave every copy at its version, and so does an import after
    the target set one copy aside."""
    url = control_plane_url
    ns = f"okf-kind-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    src = {"namespace": ns, "agent": "writer-a"}

    def at_source(op: str, **body: Any) -> dict[str, Any]:
        return _op(url, seed, SRC_ORG, op, {**src, **body})

    plain = "The staging cluster runs three replicas."
    at_source("memory.set", memory_key="fact/plain", memory_type="semantic", value=plain)
    claim = "A read-through cache halves the p95 latency of the list call."
    stated = {"memory_key": "hyp:stated", "name": "Cache halves latency", "claim": claim}
    at_source("hypothesis.record", **stated, status="supported")
    tried = {"tried": "Sent the embed calls in batches of 32.", "result": "Cost fell by a third."}
    done = {"memory_key": "exp:done", "name": "Batch of 32", "status": "done"}
    at_source("experiment.record", **done, **tried)
    statements = {
        "req:aside": "The audit log is exported to the archive every week.",
        "req:plain": "Customer data stays in the region it was written in.",
    }
    for key, statement in statements.items():
        at_source("requirement.record", memory_key=key, name=key[4:], statement=statement)
    at_source("memory.set_aside", memory_key="req:aside", reason="scope", note="next quarter")
    steps = ["Drain the queue.", "Restart the broker."]
    restart = {"name": "restart-broker", "situation": "The broker stopped.", "steps": steps}
    procedure = str(at_source("procedure.add", **restart)["memory_key"])
    # A revision keeps the row's type, so the source holds a procedural row of prose.
    at_source("memory.update", memory_key=procedure, value="Drain the queue, then restart it.")
    keys = ["fact/plain", "hyp:stated", "exp:done", *statements, procedure]

    def owned(row: dict[str, Any]) -> list[str]:
        return sorted(t for t in row["tags"] if is_reserved(t))

    # What the bundle carries that the target stores otherwise.
    assert "kind-status:supported" in owned(at_source("memory.get", memory_key="hyp:stated"))
    assert "kind-status:done" in owned(at_source("memory.get", memory_key="exp:done"))
    assert "set-aside:scope" in owned(at_source("memory.get", memory_key="req:aside"))
    revised = at_source("memory.get", memory_key=procedure)
    assert revised["memory_type"] == "procedural" and RETYPE_TAG not in revised["tags"]

    bundle = tmp_path / "bundle"
    out = ["export", "--org", SRC_ORG, "--namespace", ns, "--no-evidence", "--out", str(bundle)]
    _loom(url, seed, *out)

    def sync() -> str:
        to = ["--org", DST_ORG, "--namespace", ns, "--agent", "okf-sync", "--no-evidence"]
        return _loom(url, writer, "import", str(bundle), *to)

    def copy(key: str) -> dict[str, Any]:
        who = {"namespace": ns, "agent": "okf-sync", "memory_key": key}
        return _op(url, writer, DST_ORG, "memory.get", who)

    def stored() -> dict[str, tuple[int, int]]:
        """Each copy's version and how many versions the target holds of it."""
        return {k: (copy(k)["version"], _versions(url, writer, ns, k)) for k in keys}

    assert f"{len(keys)} written, 0 unchanged, 0 failed" in sync()
    assert [owned(copy(k)) for k in keys] == [[] for _ in keys]
    retyped = copy(procedure)
    assert retyped["memory_type"] == "semantic" and RETYPE_TAG in retyped["tags"]
    first = stored()
    assert {held for _version, held in first.values()} == {1}
    for _run in (2, 3):
        assert f"0 written, {len(keys)} unchanged, 0 failed" in sync()
        assert stored() == first

    # The target sets one copy aside: a tag of its own on the row, which a write keeps.
    aside = {"namespace": ns, "agent": "okf-sync", "memory_key": "req:plain"}
    _op(url, writer, DST_ORG, "memory.set_aside", {**aside, "reason": "priority"})
    assert "set-aside:priority" in owned(copy("req:plain"))
    parked = stored()
    assert f"0 written, {len(keys)} unchanged, 0 failed" in sync()
    assert stored() == parked
    assert "set-aside:priority" in owned(copy("req:plain"))


def test_a_chunk_that_quotes_a_copy_deleted_at_the_target_is_left_out_and_fails_no_run(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A bundle carries two raw chunks of two sessions, each quoting one concept. A writer
    of the target deletes the copy of one concept. Each later import of the unchanged
    bundle exits 0, prints the file of the chunk that quotes the deleted text, counts it
    as refused by a previous deletion and not as failed, and writes the other chunk and
    its link again."""
    url = control_plane_url
    ns = f"okf-ev-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    values = {
        "deleted": "The rota for the payments on-call changes every Monday morning.",
        "keep": "The backup of the orders database is taken at midnight.",
    }
    for key, value in values.items():
        body = {"namespace": ns, "agent": "writer-a", "memory_key": key, "value": value}
        _op(url, seed, SRC_ORG, "memory.set", {**body, "memory_type": "semantic"})
    quotes = {key: f"The user said: {value}" for key, value in values.items()}
    chunks = [
        {"session_id": f"sess-{key}", "content": quote, "memory_keys": [key]}
        for key, quote in quotes.items()
    ]
    sent = {"namespace": ns, "agent": "writer-a", "chunks": chunks}
    seeded = _op(url, seed, SRC_ORG, "memory.import_evidence", sent)
    assert (seeded["chunks_written"], seeded["links_written"]) == (2, 2)
    bundle = tmp_path / "bundle"
    _loom(url, seed, "export", "--org", SRC_ORG, "--namespace", ns, "--out", str(bundle))
    files = sorted(p.relative_to(bundle).as_posix() for p in (bundle / "evidence").rglob("*.md"))
    assert files == ["evidence/sess-deleted/00000.md", "evidence/sess-keep/00000.md"]

    def sync() -> str:
        imp = ["import", str(bundle), "--org", DST_ORG, "--namespace", ns]
        return _loom(url, writer, *imp, "--agent", "follow", "--prune")

    def served() -> dict[str, tuple[str, list[str]]]:
        """The content and linked keys of each session's chunk the target serves."""
        page = _op(url, writer, DST_ORG, "memory.export_evidence", {"namespace": ns})
        return {c["session_id"]: (c["content"], c["memory_keys"]) for c in page["chunks"]}

    digests = "0/0 session digests re-embedded by the server"
    first = sync()
    assert f"  evidence: 2/2 raw chunks (2 links), {digests}\n" in first
    assert "2 written, 0 unchanged, 0 failed (" in first
    who = {"namespace": ns, "agent": "follow"}
    gone = _op(url, writer, DST_ORG, "memory.delete", {**who, "memory_key": "deleted"})
    assert gone["tombstoned"]

    for _ in range(2):
        again = sync()
        counted = f"1/2 raw chunks (1 links), {digests}, 1 refused by a previous deletion"
        assert f"  evidence: {counted}\n" in again
        assert "  skipped evidence/sess-deleted/00000.md: refused by a previous deletion\n" in again
        assert "0 written, 1 unchanged, 0 failed, 1 refused by a previous deletion (" in again
        assert "FAILED" not in again and "import_evidence batch" not in again
        assert served()["sess-keep"] == (quotes["keep"], ["keep"])

    # The call itself: the chunk and the digest that quote the deleted text are named,
    # each in its field, and the other chunk is written.
    digest = {"session_id": "sess-deleted", "summary_text": quotes["deleted"]}
    target = {**who, "chunks": chunks, "digests": [digest]}
    answer = _op(url, writer, DST_ORG, "memory.import_evidence", target)
    counts = ("chunks_written", "links_written", "digests_written", "skipped")
    assert [answer[count] for count in counts] == [1, 1, 0, 2]
    named = (answer["forgotten_chunks"], answer["forgotten_digests"])
    assert named == (["sess-deleted:0"], ["sess-deleted"])


def test_an_imported_raw_chunk_carries_the_mark_of_its_file_and_a_held_chunk_keeps_its_source(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A bundle carries two raw chunks: one whose source its writer named, one stored
    with the default source. Each is stored under a source that reads as imported, its
    writer's behind `okf:`. The target holds a chunk of another session. After one import
    and after two, the target serves each copy once, under the import's agent, with
    `source_url` `okf:` and the path of its file in the bundle and every other field as
    the source serves it, and the chunk it held as it was written. An export of the
    target then writes the mark in each copy's file and the held chunk's source in its
    file."""
    url = control_plane_url
    ns = f"okf-mark-{uuid.uuid4().hex[:6]}"
    seed = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="seeder")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    plan = {"namespace": ns, "agent": "writer-a", "memory_key": "plan", "memory_type": "semantic"}
    _op(url, seed, SRC_ORG, "memory.set", {**plan, "value": "The release is cut on Thursday."})
    named = {"session_id": "sess-named", "content": "The user said the release is on Thursday."}
    named |= {"memory_keys": ["plan"], "line_start": 3, "line_end": 9}
    plain = {"session_id": "sess-plain", "chunk_index": 2, "content": "A note about the ferry."}
    sent = [{**named, "source_url": "transcript:sess-named"}, plain]
    at_source = {"namespace": ns, "agent": "writer-a", "chunks": sent}
    assert _op(url, seed, SRC_ORG, "memory.import_evidence", at_source)["chunks_written"] == 2
    own = {"session_id": "sess-own", "content": "A note the target holds about the harbour."}
    at_target = {"namespace": ns, "agent": "local", "chunks": [own | {"source_url": "notes:own"}]}
    assert _op(url, writer, DST_ORG, "memory.import_evidence", at_target)["chunks_written"] == 1

    def served(token: str, org: str) -> dict[str, dict[str, Any]]:
        """Each session's chunk as the Loom of `org` serves it."""
        page = _op(url, token, org, "memory.export_evidence", {"namespace": ns})
        assert len(page["chunks"]) == len({c["session_id"] for c in page["chunks"]})
        return {c["session_id"]: c for c in page["chunks"]}

    origin = served(seed, SRC_ORG)
    sources = {session: c["source_url"] for session, c in origin.items()}
    assert sources == {"sess-named": "okf:transcript:sess-named", "sess-plain": "okf:import"}
    before = served(writer, DST_ORG)
    held = (before["sess-own"]["agent"], before["sess-own"]["source_url"])
    assert held == ("local", "okf:notes:own")
    bundle = tmp_path / "bundle"
    _loom(url, seed, "export", "--org", SRC_ORG, "--namespace", ns, "--out", str(bundle))
    files = {
        "sess-named": "evidence/sess-named/00000.md",
        "sess-plain": "evidence/sess-plain/00002.md",
    }
    assert all((bundle / rel).is_file() for rel in files.values())

    marks = {session: f"okf:{rel}" for session, rel in files.items()}
    # A copy differs from the chunk it copies in its agent, its source and its date.
    copies = {
        session: origin[session] | {"agent": "follow", "source_url": mark, "created_at": ""}
        for session, mark in marks.items()
    }
    for _ in range(2):
        imp = ["import", str(bundle), "--org", DST_ORG, "--namespace", ns, "--agent", "follow"]
        assert "  evidence: 2/2 raw chunks (1 links), " in _loom(url, writer, *imp)
        after = served(writer, DST_ORG)
        assert after.pop("sess-own") == before["sess-own"]
        assert {session: c | {"created_at": ""} for session, c in after.items()} == copies

    back = tmp_path / "back"
    _loom(url, writer, "export", "--org", DST_ORG, "--namespace", ns, "--out", str(back))
    exported, _digests = okf_ev.parse_files(okf_lint.read_bundle(back))
    assert {c.session_id: c.source_url for c in exported} == marks | {"sess-own": "okf:notes:own"}


@pytest.mark.parametrize("users", [("-",), ("ana", "ben")], ids=["one user", "two users"])
def test_the_items_a_call_leaves_out_are_those_that_quote_a_text_their_own_user_deleted(
    control_plane_url: str, mint_test_token: Any, users: tuple[str, ...]
) -> None:
    """One `memory.import_evidence` call carries eight chunks and two digests under each
    user. A short text and one long enough to be found through its anchor were deleted
    at the target: both by the one user, or one by each of two. Fails when an item that
    quotes a text its own user deleted is written or not named, or when a chunk that
    quotes only the other user's deleted text, or none, is left out, named or not
    served."""
    url = control_plane_url
    ns = f"okf-refused-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="okf-sync-writer")
    short = "the orchard gate stays open on Sundays"
    long = "The rota for the payments on-call changes every Monday morning."
    deleted_by = {short: users[0], long: users[-1]}
    for at, (text, user) in enumerate(deleted_by.items()):
        who = {"namespace": ns, "agent": "follow", "user_id": user, "memory_key": f"gone-{at}"}
        _op(url, writer, DST_ORG, "memory.set", {**who, "memory_type": "semantic", "value": text})
        assert _op(url, writer, DST_ORG, "memory.delete", who)["tombstoned"]
    contents = [
        f"The user said: {short}",
        "A plain note about the parade.",
        f"Remember that {long}",
        "A plain note about the harbour.",
        f"Twice now: {long}",
        "A plain note about the ferry.",
        f"Until Friday {short.upper()}, as agreed.",
        "A plain note about the market.",
    ]

    def refused(user: str, content: str) -> bool:
        return any(
            text.lower() in content.lower() and by == user for text, by in deleted_by.items()
        )

    chunks, digests = [], []
    for n, user in enumerate(users):
        for index, content in enumerate(contents):
            where = {"session_id": f"sess-{n}-{index // 4}", "chunk_index": index % 4}
            chunks.append({**where, "user_id": user, "content": f"{index}. {content}"})
        for half, text in enumerate(deleted_by):
            summary = f"The session was about this: {text}"
            digests.append(
                {"session_id": f"sess-{n}-{half}", "user_id": user, "summary_text": summary}
            )
    answer = _op(
        url,
        writer,
        DST_ORG,
        "memory.import_evidence",
        {"namespace": ns, "agent": "follow", "chunks": chunks, "digests": digests},
    )
    left_out = [c for c in chunks if refused(c["user_id"], c["content"])]
    assert (len(left_out), len(chunks)) == (4, 8 * len(users))
    assert answer["forgotten_chunks"] == [f"{c['session_id']}:{c['chunk_index']}" for c in left_out]
    assert answer["forgotten_digests"] == [
        d["session_id"] for d in digests if refused(d["user_id"], d["summary_text"])
    ]
    # A digest that quotes no text of its user's has no source proof here: skipped, unnamed.
    counts = ("chunks_written", "digests_written", "skipped")
    assert [answer[count] for count in counts] == [
        len(chunks) - len(left_out),
        0,
        len(left_out) + len(digests),
    ]
    page = _op(url, writer, DST_ORG, "memory.export_evidence", {"namespace": ns})
    fields = itemgetter("user_id", "session_id", "chunk_index", "content")
    assert sorted(fields(c) for c in page["chunks"]) == sorted(
        fields(c) for c in chunks if c not in left_out
    )


class _Machine:
    """One of two Looms that both write, as a tenant of the server under test: an org of
    its own, a writer token, the agent it writes its own rows under, and a folder of its
    name in the repository the two share."""

    def __init__(self, url: str, mint: Any, name: str, agent: str, ns: str, repo: Path) -> None:
        self.url, self.name, self.agent, self.ns, self.repo = url, name, agent, ns, repo
        self.org = unique_org("okf" + name.replace("-", ""))
        self.token = mint(org=self.org, namespaces=[ns], subject=name)
        self.where = ["--org", self.org, "--namespace", ns]

    def op(self, op: str, **body: Any) -> dict[str, Any]:
        return _op(self.url, self.token, self.org, op, {"namespace": self.ns, **body})

    def state(self, key: str, value: str, agent: str = "", **more: Any) -> None:
        """`memory.set` of a fact, under this machine's own agent unless one is named."""
        body = {"agent": agent or self.agent, "memory_key": key, "memory_type": "semantic"}
        body |= {"value": value, "wait_for_verdict": True}
        assert self.op("memory.set", **(body | more))["status"] == "active"

    def row(self, agent: str, key: str) -> dict[str, Any]:
        """The row `agent` holds at `key`. memory.get answers another agent's row of the
        key when the agent asked for has none, which is not that row."""
        got = self.op("memory.get", agent=agent, memory_key=key)
        return got if got["found"] and got["agent"] == agent else {"found": False}

    def rows(self) -> dict[tuple[str, str], str]:
        """(agent, key) of each live row → `copy` for a row an import wrote, else `own`."""
        every = {"agent": "*", "user_id": "*", "session_id": "*", "limit": 200}
        return {
            (e["agent"], e["memory_key"]): "copy" if e["source_trace"].startswith("okf:") else "own"
            for e in self.op("memory.list", **every)["entries"]
        }

    def versions(self) -> dict[tuple[str, str], int]:
        """(agent, key) of each live row → how many versions its history holds."""
        every = {"agent": "*", "user_id": "*", "session_id": "*", "limit": 200}
        return {
            (e["agent"], e["memory_key"]): len(
                self.op(
                    "memory.history",
                    agent=e["agent"],
                    session_id=e["session_id"],
                    memory_key=e["memory_key"],
                )["rows"]
            )
            for e in self.op("memory.list", **every)["entries"]
        }

    def digests(self) -> list[tuple[str, str, str, list[str]]]:
        """(agent, user, session, the keys it repeats) of each session digest stored here."""
        page = self.op("memory.export_evidence", kind="digests")["digests"]
        return sorted((d["agent"], d["user_id"], d["session_id"], d["derived_from"]) for d in page)

    def folder(self) -> Path:
        return self.repo / self.name / self.ns

    def concepts(self) -> list[str]:
        """The concept files of this machine's folder."""
        files = okf_lint.read_bundle(self.folder())
        return sorted(rel for rel in files if okf.is_concept_path(rel))

    def import_from(self, other: _Machine, *, rc: int = 0) -> str:
        """`loom import` of the other machine's folder, by the folder of the machine."""
        imp = ["import", str(self.repo / other.name), *self.where, "--agent", f"okf-{other.name}"]
        return _loom(self.url, self.token, *imp, "--prune", rc=rc)

    def export_own(self) -> str:
        out = ["--out", str(self.folder())]
        return _loom(self.url, self.token, "export", "--own", *self.where, *out)

    def turn(self, other: _Machine, *, rc: int = 0) -> tuple[str, str]:
        """A run of this machine, as its lines without git: the import of the other
        machine's folder, '' while that folder does not exist, then the export of its own
        rows, which runs whatever the import exited with (`rc`)."""
        has_folder = (self.repo / other.name).is_dir()
        imported = self.import_from(other, rc=rc) if has_folder else ""
        return imported, self.export_own()


def _two_machines(url: str, mint: Any, tmp_path: Path, label: str) -> tuple[_Machine, _Machine]:
    ns = f"okf-{label}-{uuid.uuid4().hex[:6]}"
    repo = tmp_path / "repo"
    return (
        _Machine(url, mint, "dev-a", "ana", ns, repo),
        _Machine(url, mint, "dev-b", "ben", ns, repo),
    )


def test_two_tenants_that_both_write_exchange_their_own_rows_and_a_quiet_round_writes_none(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """Two tenants stand for two machines, each with rows of its own, one of them under a
    key both hold, dev-a with a raw chunk an import wrote, which an own export leaves
    home, and two session digests, one of a named session and one of the default
    session, and dev-b with a digest of the default session.
    Round 1: dev-a exports; dev-b exports, then imports dev-a's folder and exports.
    Round 2: dev-a imports dev-b's folder. Round 3: nothing changed.
    Fails when a machine does not end with its own rows and one copy of each of the
    other's, when a copy, a copied chunk or the digest dev-b stored is in the folder of
    the machine that holds it or comes back to the machine that wrote it, when dev-b
    stores the digest of dev-a's named session or does not store that of the default
    session under the import's agent, when its import does not count the two so, when an
    export does not count the copies or name the evidence it left out, or when the round
    with nothing changed adds a version to a row or changes a file. Each import sends
    the folder's chunks again, as any import does, and of its digests the one whose rows
    it places in the digest's own session: the default session's. The case also states what
    the evidence export does with two digests of one session id: it serves the one
    written last, so dev-b's own export writes dev-b's digest before dev-b stores dev-a's
    and not after."""
    a, b = _two_machines(control_plane_url, mint_test_token, tmp_path, "own")
    texts = {
        (a, "a-fact"): "The deploy window for the billing service opens on Tuesday at nine.",
        (a, "shared"): "The on-call rota for the payments team changes every Monday morning.",
        (b, "b-fact"): "The staging cluster for the ledger service runs three replicas.",
        (b, "shared"): "The backup of the invoices database is verified each Sunday.",
    }
    for (machine, key), text in texts.items():
        machine.state(key, text)
    # A digest is stored beside the rows it repeats, word for word: one of a named
    # session, and one of the default session, whose row has no user.
    talk = "The retro for the ledger migration is held on the last Friday of the month."
    a.state("a-talk", talk, session_id="sess-a")
    chunk = {"session_id": "sess-a", "content": "The user said the window opens on Tuesday."}
    chunk |= {"source_url": "transcript:sess-a", "memory_keys": ["a-fact"]}
    named = {"session_id": "sess-a", "summary_text": talk}
    named |= {"key_facts": [talk], "derived_from": ["a-talk"]}
    fact = texts[(a, "a-fact")]
    plain = {"session_id": "-", "summary_text": fact}
    plain |= {"key_facts": [fact], "derived_from": ["a-fact"]}
    stored = a.op("memory.import_evidence", agent="ana", chunks=[chunk], digests=[named, plain])
    assert (stored["chunks_written"], stored["digests_written"]) == (1, 2), stored
    # dev-b holds a digest of the default session too.
    theirs = texts[(b, "b-fact")]
    b_plain = {"session_id": "-", "summary_text": theirs}
    b_plain |= {"key_facts": [theirs], "derived_from": ["b-fact"]}
    assert b.op("memory.import_evidence", agent="ben", digests=[b_plain])["digests_written"] == 1

    # Round 1: dev-b has no folder yet, so dev-a's run is its export alone.
    skipped, exported = a.turn(b)
    assert skipped == "" and "wrote 3 concepts, 0 raw chunks, 2 session digests, " in exported
    assert "removed), 0 rows left out as copies (--own)" in exported
    chunk_home = "1 raw chunk(s) an import wrote or memory.set derived from a value"
    assert f"  --own left out {chunk_home}" in exported.splitlines()
    # Before dev-b has imported anything, its own export carries its digest.
    b_digest = b.folder() / "digests" / "untitled.md"
    assert "wrote 2 concepts, 0 raw chunks, 1 session digests, " in b.export_own()
    assert b_digest.is_file() and b.digests() == [("ben", "-", "-", ["b-fact"])]
    imported, exported = b.turn(a)
    assert "3 written, 0 unchanged, 0 failed (" in imported
    # A digest travels with its rows: the import places every copy in session `-` under
    # its agent, so it sends the default session's digest, which the target embeds and
    # stores beside the copy it repeats, and does not send the named session's.
    evidence = (
        "  evidence: 0/0 raw chunks (0 links), "
        "1/2 session digests re-embedded by the server, 1 digest(s) not sent"
    )
    assert [line for line in imported.splitlines() if line.startswith("  evidence: ")] == [evidence]
    # The evidence export serves one digest for each session id, the one written last:
    # from here on the copy, which every import writes again.
    assert b.digests() == [("okf-dev-a", "-", "-", ["a-fact"])]
    # The digest dev-b stored repeats a copy, so it stays out of dev-b's folder, and
    # dev-b's own digest of the session is no longer read: its file leaves the folder.
    assert "wrote 2 concepts, 0 raw chunks, 0 session digests, " in exported
    assert not b_digest.exists()
    assert "removed), 3 rows left out as copies (--own)" in exported
    left = "  --own left out 1 session digest(s) not built from this Loom's own rows alone"
    assert left in exported.splitlines()

    # Round 2: dev-a takes dev-b's rows, and dev-b finds nothing new in dev-a's folder.
    imported, exported = a.turn(b)
    assert "2 written, 0 unchanged, 0 failed (" in imported
    assert "removed), 2 rows left out as copies (--own)" in exported
    assert "0 written, 3 unchanged, 0 failed (" in b.turn(a)[0]

    own, copy = {"shared": "own"}, {"shared": "copy"}
    assert a.rows() == {
        **{("ana", key): kind for key, kind in ({"a-fact": "own", "a-talk": "own"} | own).items()},
        **{("okf-dev-b", key): kind for key, kind in ({"b-fact": "copy"} | copy).items()},
    }
    assert b.rows() == {
        **{("ben", key): kind for key, kind in ({"b-fact": "own"} | own).items()},
        **{
            ("okf-dev-a", key): kind
            for key, kind in ({"a-fact": "copy", "a-talk": "copy"} | copy).items()
        },
    }
    # Two texts under one key are two rows on each machine, and neither is flagged.
    for machine, other, agent in ((a, b, "ana"), (b, a, "ben")):
        mine, theirs = machine.row(agent, "shared"), machine.row(f"okf-{other.name}", "shared")
        assert (mine["value"], mine["status"]) == (texts[(machine, "shared")], "active")
        assert (theirs["value"], theirs["status"]) == (texts[(other, "shared")], "active")
        assert theirs["source_trace"] == "okf:semantic/shared.md"
    assert a.concepts() == ["semantic/a-fact.md", "semantic/a-talk.md", "semantic/shared.md"]
    assert b.concepts() == ["semantic/b-fact.md", "semantic/shared.md"]
    # dev-a's chunk is on dev-a once, under the source the import stored; dev-b holds
    # none, and dev-b's folder holds no evidence.
    served = {m.name: m.op("memory.export_evidence")["chunks"] for m in (a, b)}
    sources = {name: [(c["agent"], c["source_url"]) for c in page] for name, page in served.items()}
    assert sources == {"dev-a": [("ana", "okf:transcript:sess-a")], "dev-b": []}
    assert okf_ev.parse_files(okf_lint.read_bundle(b.folder())) == ([], [])
    # dev-a's two digests are in dev-a's folder and stored on dev-a. dev-b stores the
    # default session's, once, under the import's agent.
    travelled = okf_ev.parse_files(okf_lint.read_bundle(a.folder()))[1]
    assert sorted((d.session_id, d.derived_from) for d in travelled) == [
        ("-", ["a-fact"]),
        ("sess-a", ["a-talk"]),
    ]
    assert a.digests() == [("ana", "-", "-", ["a-fact"]), ("ana", "-", "sess-a", ["a-talk"])]
    assert b.digests() == [("okf-dev-a", "-", "-", ["a-fact"])]

    # Round 3: nothing changed on either machine.
    def state() -> tuple[dict[str, str], list[dict[tuple[str, str], int]], list[Any]]:
        days = [okf_lint.generation_pointer(okf_lint.read_bundle(m.folder())) for m in (a, b)]
        files = okf_lint.read_bundle(a.repo)
        return files, [a.versions(), b.versions()], [day["exported_at"] for day in days]

    files, versions, days = state()
    for machine, other, copies in ((a, b, 2), (b, a, 3)):
        imported, exported = machine.turn(other)
        assert f"0 written, {copies} unchanged, 0 failed (" in imported
        assert ", 0 pruned" in imported
        assert "(0 new files, " in exported
        assert f", 0 removed), {copies} rows left out as copies (--own)" in exported
    # The last import, dev-b's, sent the default session's digest again.
    assert evidence in imported.splitlines()
    after, versions_after, days_after = state()
    assert versions_after == versions
    # The root index and the log carry the day of the export: a run past midnight
    # rewrites those two files of each folder, and no other.
    changed = {rel for rel in files.keys() | after.keys() if files.get(rel) != after.get(rel)}
    dated = {f"{m.name}/{m.ns}/{name}" for m in (a, b) for name in ("index.md", "log.md")}
    assert changed <= dated and (not changed or days_after != days)


def test_a_delete_or_an_edit_reaches_the_other_machine_as_the_rule_for_each_says(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """Two machines hold each other's rows as copies. Then, each on a key of its own:
    dev-a deletes a row it wrote and edits another; dev-b deletes a copy, edits one with
    `memory.update` (the import's trace stays), rewrites two with `memory.set` under the
    import's agent, and writes its own row under a key dev-a holds; dev-a deletes its row
    of a fact both wrote with one text, under one key and under two.

    Fails when a row deleted by its writer stays on the other machine or its text is
    refused there; when a deleted copy fails a run, comes back, or changes anything on
    the machine that wrote the row; when an edit that keeps the trace survives the next
    import; when a copy rewritten under the import's agent is not carried by its
    machine's own export, does not make each import there exit 1, or still does once its
    writer changed the fact or the rewritten row was deleted; when two rows under one
    key are fewer than two on either machine; or when a fact both machines wrote is gone
    from the machine that kept its row."""
    a, b = _two_machines(control_plane_url, mint_test_token, tmp_path, "rule")
    said = {
        "gone": "The cache for the search service is flushed after each deploy.",
        "edited": "The rota for the support desk is published on the first of the month.",
        "copy-deleted": "The archive of the audit log is rotated every ninety days.",
        "copy-updated": "The canary for the checkout service takes five percent of traffic.",
        "copy-rewritten": "The export of the ledger tables starts at two in the morning.",
        "copy-reset": "The firewall of the build farm allows the artifact store only.",
        "both": "The dashboards for the storage team are reviewed on Thursdays.",
    }
    one_key = "The pager for the gateway escalates after ten minutes without an answer."
    two_keys = "The certificates of the mail relay are renewed thirty days before expiry."
    for key, text in said.items():
        a.state(key, text)
    a.state("both-deleted", one_key)
    a.state("a-twin", two_keys)
    b.state("b-fact", "The runbook for the queue workers lives beside their manifests.")
    b.state("both-deleted", one_key)
    b.state("b-twin", two_keys)

    def copy(machine: _Machine, other: _Machine, key: str) -> dict[str, Any]:
        return machine.row(f"okf-{other.name}", key)

    # Two rounds: each machine holds the other's rows. One text under two keys is one row
    # on each machine, into which each import merges the other machine's concept.
    a.turn(b)
    imported, exported = b.turn(a)
    assert "9 rows from the bundle" in imported
    assert "8 written, 0 unchanged, 0 failed, 1 merged into another key (" in imported
    assert "removed), 8 rows left out as copies (--own)" in exported
    imported, _exported = a.turn(b)
    assert "2 written, 0 unchanged, 0 failed, 1 merged into another key (" in imported
    assert "0 written, 8 unchanged, 0 failed, 1 merged into another key (" in b.turn(a)[0]
    assert not copy(b, a, "a-twin")["found"] and not copy(a, b, "b-twin")["found"]
    assert copy(b, a, "both-deleted")["value"] == copy(a, b, "both-deleted")["value"] == one_key

    edited = "The rota for the support desk is published on the last Friday of the month."
    assert a.op("memory.delete", agent="ana", memory_key="gone")["tombstoned"]
    a.state("edited", edited)
    assert a.op("memory.delete", agent="ana", memory_key="both-deleted")["tombstoned"]
    assert a.op("memory.delete", agent="ana", memory_key="a-twin")["tombstoned"]
    theirs = {"agent": "okf-dev-a"}
    assert b.op("memory.delete", **theirs, memory_key="copy-deleted")["tombstoned"]
    updated = "The canary for the checkout service takes ten percent of traffic."
    assert b.op("memory.update", **theirs, memory_key="copy-updated", value=updated)["updated"]
    assert copy(b, a, "copy-updated")["source_trace"] == "okf:semantic/copy-updated.md"
    rewritten = {
        "copy-rewritten": "The export of the ledger tables starts at four in the morning.",
        "copy-reset": "The firewall of the build farm allows the artifact store and the mirror.",
    }
    for key, text in rewritten.items():
        b.state(key, text, agent="okf-dev-a")
    assert not copy(b, a, "copy-rewritten")["source_trace"].startswith("okf:")
    b.state("both", "The dashboards for the storage team are owned by the on-call engineer.")

    # Round 3. dev-a refuses the text it deleted under another key, and its export
    # removes the files of the three rows it deleted.
    refused = "1 refused by a previous deletion"
    imported, exported = a.turn(b)
    assert "  skipped semantic/b-twin.md: refused by a previous deletion" in imported.splitlines()
    assert f"0 written, 2 unchanged, 0 failed, {refused} (" in imported
    assert ", 3 removed), 2 rows left out as copies (--own)" in exported
    assert copy(a, b, "both-deleted")["status"] == "active"

    # dev-b: the copies of the deleted rows are withdrawn, the edit arrives, the deleted
    # copy stays deleted, the edit that kept the trace is written over, and the two rows
    # rewritten under the import's agent are named and fail the run.
    moved_on = [
        f"  ✗ semantic/{key}.md: changed in Loom since the export, not written: "
        "export again and re-apply any edit of this file"
        for key in rewritten
    ]
    imported, exported = b.turn(a, rc=1)
    lines = imported.splitlines()
    assert "  skipped semantic/copy-deleted.md: refused by a previous deletion" in lines
    assert all(line in lines for line in moved_on)
    counted = f"0 failed, {refused}, 2 changed in Loom since the export ("
    assert f"2 written, 1 unchanged, {counted}" in imported and ", 2 pruned" in imported
    assert not copy(b, a, "gone")["found"] and not copy(b, a, "both-deleted")["found"]
    assert copy(b, a, "edited")["value"] == edited
    assert not copy(b, a, "copy-deleted")["found"]
    assert copy(b, a, "copy-updated")["value"] == said["copy-updated"]
    assert all(copy(b, a, key)["value"] == text for key, text in rewritten.items())
    # The rows rewritten under the import's agent are dev-b's own, so its export has them.
    assert "removed), 3 rows left out as copies (--own)" in exported
    assert b.concepts() == sorted(
        f"semantic/{key}.md"
        for key in ("b-fact", "b-twin", "both", "both-deleted", "copy-reset", "copy-rewritten")
    )
    # The writer of a deleted copy sees nothing: its row and its file stay.
    assert a.row("ana", "copy-deleted")["value"] == said["copy-deleted"]
    assert "semantic/copy-deleted.md" in a.concepts()

    # Round 4. dev-a gets copies of dev-b's row under the key both hold, and of its own
    # two facts as dev-b rewrote them; dev-b's import fails again.
    imported, exported = a.turn(b)
    assert f"3 written, 2 unchanged, 0 failed, {refused} (" in imported
    assert "removed), 5 rows left out as copies (--own)" in exported
    assert all(copy(a, b, key)["value"] == text for key, text in rewritten.items())
    assert a.row("ana", "both")["value"] == said["both"]
    assert copy(a, b, "both")["value"].endswith("owned by the on-call engineer.")
    assert copy(b, a, "both")["value"] == said["both"]
    imported, _exported = b.turn(a, rc=1)
    assert f"0 written, 3 unchanged, {counted}" in imported

    # What ends the failure: the writer changes the fact, or the rewritten row is deleted.
    changed = "The export of the ledger tables starts at three in the morning."
    a.state("copy-rewritten", changed)
    assert b.op("memory.delete", **theirs, memory_key="copy-reset")["tombstoned"]
    a.turn(b)
    imported, exported = b.turn(a)
    assert f"2 written, 3 unchanged, 0 failed, {refused} (" in imported
    restored = {"copy-rewritten": changed, "copy-reset": said["copy-reset"]}
    for key, text in restored.items():
        back = copy(b, a, key)
        assert (back["value"], back["source_trace"]) == (text, f"okf:semantic/{key}.md")
    assert ", 2 removed), 5 rows left out as copies (--own)" in exported
    imported, _exported = a.turn(b)
    assert ", 2 pruned" in imported
    assert not any(copy(a, b, key)["found"] for key in rewritten)

    kept = ("edited", "copy-deleted", "copy-updated", "copy-rewritten", "copy-reset", "both")
    held = ("b-fact", "both-deleted", "both")
    assert a.rows() == {
        **{("ana", key): "own" for key in kept},
        **{("okf-dev-b", key): "copy" for key in held},
    }
    assert b.rows() == {
        **{("ben", key): "own" for key in (*held, "b-twin")},
        **{("okf-dev-a", key): "copy" for key in kept if key != "copy-deleted"},
    }
    # A prune refuses no text: dev-b's own row of the fact dev-a deleted is still edited.
    mine = {"agent": "ben", "memory_key": "both-deleted"}
    assert b.op("memory.update", **mine, tags=["reviewed"])["updated"]


def test_a_machine_that_holds_copies_only_exports_an_empty_folder_which_the_other_imports(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """dev-b deletes the last row it wrote, moves one of its copies to another key and
    sets another, a decision, aside. Fails when its own export then writes a concept,
    the moved or the set-aside copy included, or is not marked complete; when dev-a's
    import of that folder by the machine's folder does not withdraw the copy of the
    deleted row and exit 0; or when the import of the namespace's folder by its own
    path is not refused."""
    a, b = _two_machines(control_plane_url, mint_test_token, tmp_path, "empty")
    a.state("plan", "The release of the billing service is cut on Thursday.")
    decided = {"memory_type": "decision", "tags": ["decision", "decision:proposed"]}
    a.state("choice", "The ledger writes take a row lock before the batch starts.", **decided)
    b.state("b-last", "The mirror of the package index is refreshed every hour.")
    a.turn(b)
    b.turn(a)
    a.turn(b)
    assert a.rows()[("okf-dev-b", "b-last")] == "copy"

    assert b.op("memory.delete", agent="ben", memory_key="b-last")["tombstoned"]
    theirs = {"agent": "okf-dev-a"}
    b.op("memory.move", **theirs, from_key="plan", to_key="plan-moved", keep_redirect=False)
    aside = b.op("memory.set_aside", **theirs, memory_key="choice", reason="priority")
    assert [row["changed"] for row in aside["rows"]] == [True]
    assert b.rows() == {("okf-dev-a", "plan-moved"): "copy", ("okf-dev-a", "choice"): "copy"}

    exported = b.export_own()
    assert "wrote 0 concepts, " in exported
    # The file of the deleted row and the index of the type folder it leaves empty.
    assert ", 2 removed), 2 rows left out as copies (--own)" in exported
    pointer = okf_lint.generation_pointer(okf_lint.read_bundle(b.folder()))
    assert (pointer["concepts"], pointer["complete"], b.concepts()) == (0, True, [])

    by_path = ["import", str(b.folder()), *a.where, "--agent", "okf-dev-b", "--prune"]
    refusal = _loom(a.url, a.token, *by_path, rc=2)
    assert "refusing to prune: the bundle has no concepts" in refusal
    assert a.rows()[("okf-dev-b", "b-last")] == "copy"
    assert ", 1 pruned" in a.import_from(b)
    assert a.rows() == {("ana", "plan"): "own", ("ana", "choice"): "own"}


_PAGER = "The pager rotation for the storage team starts on Wednesday."
_REVIEW = "The capacity review for the storage team is held in March."
_Digests = list[tuple[str, str, str, list[str]]]


def _with_digests(url: str, mint: Any, tmp_path: Path) -> tuple[_Machine, _Digests]:
    """A tenant that holds the rows of three agents, one of them `-`, and a session digest
    of each, with the digests it holds: `ana`'s of two keys, held in an order that is not
    the sorted one, and one of one key for `ben` and for `-`."""
    old = _Machine(url, mint, "old", "ana", f"okf-restore-{uuid.uuid4().hex[:6]}", tmp_path)
    alone = "The staging cluster for the ledger service runs three replicas."
    plain = "The backup of the invoices database is verified each Sunday."
    old.state("b-first", _PAGER, session_id="s-two")
    old.state("a-second", _REVIEW, session_id="s-two")
    old.state("c-alone", alone, agent="ben", session_id="s-one")
    old.state("d-plain", plain, agent="-", session_id="s-none")
    two = {"session_id": "s-two", "summary_text": f"{_PAGER}\n{_REVIEW}"}
    two |= {"key_facts": [_PAGER, _REVIEW], "derived_from": ["b-first", "a-second"]}
    one = {"session_id": "s-one", "summary_text": alone}
    one |= {"key_facts": [alone], "derived_from": ["c-alone"]}
    none = {"session_id": "s-none", "summary_text": plain}
    none |= {"key_facts": [plain], "derived_from": ["d-plain"]}
    for agent, digest in (("ana", two), ("ben", one), ("-", none)):
        stored = old.op("memory.import_evidence", agent=agent, digests=[digest])
        assert stored["digests_written"] == 1, stored
    held = [
        ("-", "-", "s-none", ["d-plain"]),
        ("ana", "-", "s-two", ["b-first", "a-second"]),
        ("ben", "-", "s-one", ["c-alone"]),
    ]
    assert old.digests() == held
    return old, held


def _exported(machine: _Machine, out: Path, concepts: int) -> Path:
    """`loom export` of every row of the machine's namespace, with its three digests."""
    exported = _loom(machine.url, machine.token, "export", *machine.where, "--out", str(out))
    assert f"wrote {concepts} concepts, 0 raw chunks, 3 session digests, " in exported
    return out


def _evidence_lines(printed: str) -> list[str]:
    """What an import printed of its evidence: each item the target left out, then the
    counts."""
    return [
        line for line in printed.splitlines() if line.startswith(("  skipped ", "  evidence: "))
    ]


def test_a_restore_stores_each_session_digest_under_its_own_agent_with_its_keys_in_order(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """`loom export` of a namespace, then `loom import` of the folder with no `--agent`
    into another tenant, as a restore on a new machine runs it, and that import again.
    The namespace holds the rows of three agents, one of them `-`, and a session digest
    of each: one of two keys, held in an order that is not the sorted one, and two of
    one key.
    Fails when a digest file names its keys in another order than the source holds them,
    when either import does not store the three digests, each under its own agent with
    its keys in that order, or when its evidence line does not count them as written.
    The target stores a digest only where it finds the rows the digest repeats: under
    the agent of the call, where the restore puts each row under its writer's, and with
    the row of each key holding the key fact at the same position. The second import
    finds the rows of the first, which are copies, so it sends each digest again."""
    url = control_plane_url
    old, held = _with_digests(url, mint_test_token, tmp_path)
    out = _exported(old, tmp_path / "bundle", 4)
    _chunks, digests = okf_ev.parse_files(okf_lint.read_bundle(out))
    assert sorted((d.agent, d.user_id, d.session_id, d.derived_from) for d in digests) == held

    new = _Machine(url, mint_test_token, "new", "ana", old.ns, tmp_path)
    for rows in ("4 written, 0 unchanged, 0 failed (", "0 written, 4 unchanged, 0 failed ("):
        imported = _loom(url, new.token, "import", str(out), *new.where)
        assert rows in imported
        assert _evidence_lines(imported) == [
            "  evidence: 0/0 raw chunks (0 links), 3/3 session digests re-embedded by the server"
        ]
        assert new.digests() == held
    copies = [("-", "d-plain"), ("ana", "a-second"), ("ana", "b-first"), ("ben", "c-alone")]
    assert new.rows() == dict.fromkeys(copies, "copy")


def _digest_rows(ch_client: Any, machine: _Machine) -> list[tuple[Any, ...]]:
    """Each session digest of the machine's namespace as stored: `(agent, session_id,
    derived_from, run_id, created_at, version)`. A digest stored again is a new version
    of its row, with the time and the run of that write."""
    res = ch_client.query(
        "SELECT agent, session_id, derived_from, run_id, created_at, version "
        "FROM loom.session_summaries FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "ORDER BY agent, session_id",
        parameters={"org": machine.org, "ns": machine.ns},
    )
    return [tuple(row) for row in res.result_rows]


def test_a_bundle_coming_home_stores_no_digest_of_a_session_its_namespace_wrote_in(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """`loom export` of a namespace, then `loom import` of the folder with no `--agent`
    into that namespace: the round trip on one machine. One session's digest changed
    between the two: the export wrote its digest of two keys, and the namespace then
    stored one of three, the third a row the bundle holds.
    Fails when the import stores a digest again: the rows each one repeats are where
    the export read them, unchanged, so the target takes it, as a new version written
    at the time of the import under no run, and the bundle's digest of two keys takes
    the place of the session's digest of three. Fails also when the evidence line does
    not count the three digests as not sent, or when the import writes a row or exits
    1."""
    url = control_plane_url
    old, held = _with_digests(url, mint_test_token, tmp_path)
    third = "The retro for the ledger migration is held on the last Friday of the month."
    old.state("c-third", third, session_id="s-two")
    out = _exported(old, tmp_path / "bundle", 5)
    three = {"session_id": "s-two", "summary_text": f"{_PAGER}\n{_REVIEW}\n{third}"}
    three |= {"key_facts": [_PAGER, _REVIEW, third]}
    three |= {"derived_from": ["b-first", "a-second", "c-third"]}
    stored = old.op("memory.import_evidence", agent="ana", digests=[three])
    assert stored["digests_written"] == 1, stored
    grown = [held[0], ("ana", "-", "s-two", three["derived_from"]), held[2]]
    rows = _digest_rows(ch_client, old)
    assert old.digests() == grown and [row[:3] for row in rows] == [
        (agent, session, keys) for agent, _user, session, keys in grown
    ]

    imported = _loom(url, old.token, "import", str(out), *old.where)
    assert "0 written, 5 unchanged, 0 failed (" in imported
    assert _evidence_lines(imported) == [
        "  evidence: 0/0 raw chunks (0 links), "
        "0/3 session digests re-embedded by the server, 3 digest(s) not sent"
    ]
    assert _digest_rows(ch_client, old) == rows
    assert old.digests() == grown


def test_without_a_token_a_server_without_sign_in_takes_an_export_and_a_pruning_import(
    control_plane_url: str, tmp_path: Path
) -> None:
    """With no token, as on Loom Lite: a first write registers its namespace, which the
    caller's listing then names; `loom export` and `loom import` run in the org the server
    acts in, and `--prune` removes the copy whose source was deleted, which the server
    stamped with no actor."""
    url = control_plane_url
    probe = httpx.post(f"{url}/v1/namespace.list_mine", json={"org": ""})
    if probe.status_code == 401:
        pytest.skip("the server requires sign-in")
    src, dst = (f"okf-{name}-{uuid.uuid4().hex[:6]}" for name in ("tlsrc", "tldst"))
    home = tmp_path / "home"
    home.mkdir()
    for key in ("keep", "gone"):
        body = {"namespace": src, "agent": "claude", "memory_key": key, "value": f"Row {key}."}
        _op(url, "", "", "memory.set", {**body, "memory_type": "semantic"})
    # The listing an export of every namespace reads without a token.
    listed = _op(url, "", "", "namespace.list_mine", {})["rows"]
    assert src in {row["namespace"] for row in listed}

    def export_and_import(out: Path, *flags: str) -> str:
        _loom(url, "", "export", "--namespace", src, "--out", str(out), home=home)
        imp = ["import", str(out), "--namespace", dst, "--agent", "okf-sync", *flags]
        return _loom(url, "", *imp, home=home)

    assert "2 written" in export_and_import(tmp_path / "b1")
    _op(url, "", "", "memory.delete", {"namespace": src, "agent": "claude", "memory_key": "gone"})
    assert "1 pruned" in export_and_import(tmp_path / "b2", "--prune")
    kept = _op(url, "", "", "memory.list", {"namespace": dst})["entries"]
    assert sorted(e["memory_key"] for e in kept) == ["keep"]


def test_without_a_token_the_single_user_manages_the_namespace_a_first_write_registered(
    control_plane_url: str,
) -> None:
    """A restore into a namespace that exists needs its admin: the first write without a
    token makes the single user that admin, as `namespace.register` would have."""
    url = control_plane_url
    if httpx.post(f"{url}/v1/namespace.list_mine", json={"org": ""}).status_code == 401:
        pytest.skip("the server requires sign-in")
    ns = f"okf-tladmin-{uuid.uuid4().hex[:6]}"
    body = {"namespace": ns, "agent": "claude", "memory_key": "k", "value": "Row k."}
    _op(url, "", "", "memory.set", body)
    snapshot = _op(url, "", "", "namespace.snapshot", {"namespace": ns})
    _op(
        url,
        "",
        "",
        "namespace.restore",
        {"target_namespace": ns, "payload": snapshot, "overwrite": True},
    )


def test_without_a_token_a_server_without_sign_in_moves_the_memories_of_org_star(
    control_plane_url: str, ch_target_required: None, tmp_path: Path
) -> None:
    """The upgrade guide's way out for a deployment that ran with `*` as its self-signup
    org. Without a token, `loom export --org '*'` writes a folder for each namespace
    registered under `*`, as an account's is. A namespace a write without a token started
    there has no registry row: `loom namespaces-adopt` names it, and its own export writes
    its folder, outside the others for a name outside the naming rule. The import with
    `--org` copies each into that org, the odd name under a new one, and leaves `*` as it
    was."""
    url = control_plane_url
    if httpx.post(f"{url}/v1/namespace.list_mine", json={"org": ""}).status_code == 401:
        pytest.skip("the server requires sign-in")
    tag = uuid.uuid4().hex[:6]
    account, bare, renamed = (f"okf-{n}-{tag}" for n in ("star", "bare", "odd"))
    odd = renamed.replace("-", "_")
    new_org = unique_org("okfstar")
    home = tmp_path / "home"
    home.mkdir()
    _op(url, "", "*", "namespace.register", {"namespace": account, "owner_email": "you"})
    rows = {"one": ("claude", "Row one."), "two": ("codex", "Row two.")}
    for ns in (account, bare, odd):
        for key, (agent, value) in rows.items():
            body = {"namespace": ns, "agent": agent, "memory_key": key, "value": value}
            _op(url, "", "*", "memory.set", {**body, "memory_type": "semantic"})

    def listed(org: str, namespace: str) -> dict[str, tuple[str, str]]:
        entries = _op(url, "", org, "memory.list", {"namespace": namespace})["entries"]
        return {e["memory_key"]: (e["agent"], e["value"]) for e in entries}

    out, odd_out = tmp_path / "star", tmp_path / "odd"
    _loom(url, "", "export", "--org", "*", "--out", str(out), home=home)
    assert (out / account / "index.md").is_file()
    assert not (out / bare).exists()
    # A store command: it reads the stores this process's environment names.
    adopt = subprocess.run(
        [
            sys.executable,
            "-m",
            "server.cli",
            "namespaces-adopt",
            "--org",
            "*",
            "--owner",
            "you",
            "--namespace",
            account,
            "--namespace",
            bare,
            "--namespace",
            odd,
        ],
        cwd=ROOT,
        env={**os.environ, "LOOM_ENV_FILE": ""},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert adopt.returncode == 0, adopt.stdout + adopt.stderr
    assert bare in adopt.stdout and odd in adopt.stdout and account not in adopt.stdout
    for ns, folder in ((bare, out / bare), (odd, odd_out)):
        _loom(url, "", "export", "--org", "*", "--namespace", ns, "--out", str(folder), home=home)
    # The export of every namespace wrote those of other runs and cases too.
    for folder in out.iterdir():
        if folder.name not in (account, bare):
            shutil.rmtree(folder)
    _loom(url, "", "import", str(out), "--org", new_org, home=home)
    _loom(url, "", "import", str(odd_out), "--namespace", renamed, "--org", new_org, home=home)
    assert listed("*", account) == listed("*", bare) == listed("*", odd) == rows
    assert listed(new_org, account) == listed(new_org, bare) == listed(new_org, renamed) == rows


def test_without_a_token_a_call_that_names_org_dash_acts_in_the_org_of_the_server(
    control_plane_url: str,
) -> None:
    """A call's `-` names the org it acts in, so no call reaches a row stored under `-`."""
    url = control_plane_url
    if httpx.post(f"{url}/v1/namespace.list_mine", json={"org": ""}).status_code == 401:
        pytest.skip("the server requires sign-in")
    ns = f"okf-dash-{uuid.uuid4().hex[:6]}"
    body = {"namespace": ns, "agent": "claude", "memory_key": "k", "value": "Row k."}
    _op(url, "", "-", "memory.set", body)
    entries = _op(url, "", "", "memory.list", {"namespace": ns})["entries"]
    assert [(e["memory_key"], e["value"]) for e in entries] == [("k", "Row k.")]


def test_two_pinned_imports_keep_both_users_through_a_bundle(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """Two users restore the same chunk at one index with different links. Both copies
    must survive the namespace export and the import of its files on another target."""
    url = control_plane_url
    ns = f"okf-users-{uuid.uuid4().hex[:6]}"
    bundle = tmp_path / "bundle"
    users = ("alice", "bob")
    for user in users:
        token = mint_test_token(
            org=SRC_ORG, namespaces=[ns], subject=f"writer-{user}", read_user_id=user
        )
        chunk = {
            "session_id": "shared",
            "content": "The lighthouse flashes every ten seconds.",
            "user_id": "source",
            "memory_keys": ["common", f"note-{user}"],
        }
        wrote = _op(
            url,
            token,
            SRC_ORG,
            "memory.import_evidence",
            {"namespace": ns, "agent": "bot", "chunks": [chunk]},
        )
        assert (wrote["chunks_written"], wrote["links_written"]) == (1, 2)
    reader = mint_test_token(org=SRC_ORG, namespaces=[ns], subject="reader")
    writer = mint_test_token(org=DST_ORG, namespaces=[ns], subject="writer")
    _loom(url, reader, "export", "--org", SRC_ORG, "--namespace", ns, "--out", str(bundle))
    assert len(list((bundle / "evidence").rglob("*.md"))) == 2
    _loom(url, writer, "import", str(bundle), "--org", DST_ORG, "--namespace", ns)
    page = _op(url, writer, DST_ORG, "memory.export_evidence", {"namespace": ns})
    assert [(c["user_id"], c["memory_keys"]) for c in page["chunks"]] == [
        (u, ["common", f"note-{u}"]) for u in users
    ]
