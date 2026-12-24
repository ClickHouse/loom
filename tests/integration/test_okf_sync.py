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
user's row with its text, and one retired by a decision at the source; a copy deleted at
the target, which stays deleted and fails no run, beside one marked wrong there, which
stays rejected until its content changes at the source; a copy a prune removed, whose text
is written again when its concept returns or its key is renamed at the source, and which
leaves the target's own row of that text editable; a raw chunk that quotes the deleted
copy, which is left out while the chunk beside it is written; a raw chunk an import wrote,
which carries the mark of its file, beside a chunk of the target's own, which keeps its
source; the chunks and digests of
one call under one user and under two, of which those that quote a text their own user
deleted are left out and no other; rows the target stores with other tags or another type
than the bundle sends, which are written once; new concepts written in batches, which
store the rows a `memory.set` of each stores, are left alone by a second run, land as
proposals under a review rule and leave a blacklisted one refused alone; and the commands
with no token on a server without sign-in, as Loom Lite runs."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import okf as cli_okf
from server.memory.domain import okf_bundle, okf_lint
from server.memory.domain import okf_evidence as okf_ev
from server.memory.domain.procedural_contract import RETYPE_TAG
from server.memory.domain.record_kinds import is_reserved
from tests.integration._resources import require_independent_review, unique_org

SRC_ORG, DST_ORG = unique_org("okfsrc"), unique_org("okfdst")
ROOT = Path(__file__).resolve().parents[2]


def _op(url: str, token: str, org: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The op's answer; with token '' the call goes without one."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = httpx.post(f"{url}/v1/{op}", json={"org": org, **body}, headers=headers)
    assert r.status_code == 200, r.text
    return dict(r.json())


# The CLI with no concept written in a batch: every one goes through memory.set.
_SET_ONLY = (
    "import sys; from server.cli import main, okf; "
    "okf._bulk_eligible = lambda *_: False; sys.exit(main())"
)


def _loom(
    url: str,
    token: str,
    *argv: str,
    rc: int = 0,
    home: Path | None = None,
    set_only: bool = False,
) -> str:
    """The command's output; with token '' it runs with no token, from `home`, which
    holds no saved one. `set_only` runs it with every concept written by memory.set."""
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
        [sys.executable, *(["-c", _SET_ONLY] if set_only else ["-m", "server.cli"]), *argv]
        + ["--server-url", url]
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
    _op(url, token, org, "memory.set", fact)
    for key, value in (("notes/retry-limit", rule), ("chats/retry-limit", reworded)):
        row = {"agent": "claude", "memory_key": key, "value": value, "run_id": "another-run"}
        stored = _op(url, token, org, "memory.set", {"namespace": src, **row})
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
    _op(url, token, org, "memory.set", {"namespace": held, **theirs})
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
        _op(url, token, org, "memory.set", {"namespace": src, **row, "pinned": pinned})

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


def test_an_imported_raw_chunk_carries_the_mark_of_its_file_and_an_own_chunk_keeps_its_source(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """A bundle carries two raw chunks: one whose source its writer named, one stored
    with the default source. The target holds a chunk of its own, of another session.
    After one import and after two, the target serves each copy once, under the import's
    agent, with `source_url` `okf:` and the path of its file in the bundle and every other
    field as the source serves it, and its own chunk as it was written. An export of the
    target then writes the mark in each copy's file and the own chunk's source in its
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
    own = {"session_id": "sess-own", "content": "A note this Loom wrote about the harbour."}
    at_target = {"namespace": ns, "agent": "local", "chunks": [own | {"source_url": "notes:own"}]}
    assert _op(url, writer, DST_ORG, "memory.import_evidence", at_target)["chunks_written"] == 1

    def served(token: str, org: str) -> dict[str, dict[str, Any]]:
        """Each session's chunk as the Loom of `org` serves it."""
        page = _op(url, token, org, "memory.export_evidence", {"namespace": ns})
        assert len(page["chunks"]) == len({c["session_id"] for c in page["chunks"]})
        return {c["session_id"]: c for c in page["chunks"]}

    origin = served(seed, SRC_ORG)
    sources = {session: c["source_url"] for session, c in origin.items()}
    assert sources == {"sess-named": "transcript:sess-named", "sess-plain": "okf-import"}
    before = served(writer, DST_ORG)
    assert (before["sess-own"]["agent"], before["sess-own"]["source_url"]) == ("local", "notes:own")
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
    assert {c.session_id: c.source_url for c in exported} == marks | {"sess-own": "notes:own"}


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


# Texts with few words in common: a memory.set judges a new text against the stored ones,
# and a batch does not compare its entries with each other.
_LESSONS = (
    "Backups of the billing cluster start at night and take forty minutes.",
    "A schema change waits until every replica confirms its new columns.",
    "Dashboards show stale counts while their cache is warm.",
    "Rotating a token needs the proxy to load its key file again.",
    "Slow queries are logged with whoever ran them.",
)


def _concept(key: str, value: Any, **over: Any) -> dict[str, Any]:
    """A row as an export reads it, for a bundle written without a source."""
    row: dict[str, Any] = {
        "memory_key": key,
        "memory_type": "semantic",
        "value": value,
        "tags": ["lesson"],
        "agent": "writer-a",
        "namespace": "src",
        "created_at": "2026-09-01T10:00:00",
        "valid_at": "2026-08-30T08:00:00",
        "status": "active",
        "confidence": 1.0,
        "entities": ["MergeTree"],
    }
    return {**row, **over}


def _written_bundle(root: Path, entries: list[dict[str, Any]]) -> Path:
    """The bundle a complete export of `entries` writes."""
    exported_at = datetime(2026, 9, 1, tzinfo=UTC)
    files = okf_bundle.plan_bundle(entries, namespace="src", exported_at=exported_at, complete=True)
    cli_okf._write_bundle(root, files)
    return root


# What a write stores of a concept and a read by key serves: every field but the row's
# id, version and times.
_STORED = [
    "value",
    "memory_type",
    "confidence",
    "expires_at",
    "on_expire",
    "valid_at",
    "valid_to",
    "temporal_anchor",
    "temporal_confidence",
    "pinned",
    "actor",
    "source_class",
    "evidence_class",
    "source_trace",
    "source_resource_id",
    "agent",
    "user_id",
    "session_id",
    "status",
    "superseded_by",
    "duplicate_of",
    "conflict_verdict",
    "tags",
    "entities",
    "files",
    "content_sha256",
    "char_limit",
    "verification",
    "said_by",
    "stage",
    "fact_scope",
    "sensitivity",
    "embedding_models",
]


def _copies(url: str, token: str, ns: str, keys: list[str]) -> dict[str, dict[str, Any]]:
    """`_STORED` of each of the import's rows of `keys` that the target holds."""
    who = {"namespace": ns, "agent": "okf-sync", "memory_keys": keys, "fields": _STORED}
    return dict(_op(url, token, DST_ORG, "memory.bulk_get", who)["results"])


def _audit_events(ch_client: Any, ns: str) -> dict[str, int]:
    """How many audit rows of each event the target holds for a namespace."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    res = ch_client.query(
        "SELECT event_type, count() FROM loom.audit_log WHERE org = {org:String} "
        "AND namespace = {ns:String} GROUP BY event_type",
        parameters={"org": DST_ORG, "ns": ns},
    )
    return {str(event): int(n) for event, n in res.result_rows}


def test_new_concepts_written_in_a_batch_are_the_rows_a_memory_set_of_each_stores(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """Fails when a concept written in a batch is stored otherwise than a memory.set of it
    stores it, when a first import writes one audit row per concept, or when a second
    import writes over a row a batch stored."""
    url = control_plane_url
    tag = uuid.uuid4().hex[:6]
    batched, single = f"okf-batch-{tag}", f"okf-single-{tag}"
    writer = mint_test_token(org=DST_ORG, namespaces=[batched, single], subject="okf-sync-writer")
    later = (datetime.now(UTC) + timedelta(days=400)).strftime("%Y-%m-%dT00:00:00")
    entries = [
        *[_concept(f"lesson-{i}", _LESSONS[i]) for i in range(3)],
        # No `loom.files`: the file is one the text names.
        _concept("names-a-file", "The retry loop in src/retry.py gives up after 3 tries."),
        _concept(
            "declared",
            "Replicated tables keep their log under a path per shard.",
            source_class="derived",
            valid_to=later,
            confidence=0.7,
            tags=["lesson", "storage"],
            entities=["ReplicatedMergeTree", "ZooKeeper"],
        ),
        # Stored as `semantic` with the tag that says where it came from. Their files sort
        # first, so one is the run's first write and the other goes into the batch.
        _concept("retyped-a", "Swap the signing key before it lapses.", memory_type="procedural"),
        _concept("retyped-b", "Drain each worker ahead of a restart.", memory_type="procedural"),
        _concept("object", {"service": "billing", "replicas": 3, "zone": "eu-west"}),
        _concept("contact", "Page oncall@example.com about a stuck merge."),
        # Written one at a time by both runs: a pin, and a value long enough to be chunked.
        _concept("pin", "Never raise the attempts above 3.", pinned=True),
        _concept("long", "The merge queue stalls when a part is detached. " * 40),
    ]
    keys = [e["memory_key"] for e in entries]
    bundle = _written_bundle(tmp_path / "bundle", entries)

    def sync(ns: str, **how: Any) -> str:
        to = ["--org", DST_ORG, "--namespace", ns, "--agent", "okf-sync", "--no-evidence"]
        return _loom(url, writer, "import", str(bundle), *to, **how)

    wrote = f"{len(keys)} written, 0 unchanged, 0 failed"
    assert wrote in sync(batched)
    assert wrote in sync(single, set_only=True)

    in_batches, one_by_one = _copies(url, writer, batched, keys), _copies(url, writer, single, keys)
    assert sorted(in_batches) == sorted(keys)
    for key in keys:
        assert in_batches[key] == one_by_one[key], key
    assert in_batches["names-a-file"]["files"] == ["src/retry.py"]
    assert RETYPE_TAG in in_batches["retyped-b"]["tags"]

    # The first new concept, the pin and the long value by memory.set; the other eight in
    # one batch, which leaves one audit row.
    events = _audit_events(ch_client, batched)
    assert (events.get("memory.set"), events.get("memory.bulk_set")) == (3, 1)
    assert _audit_events(ch_client, single).get("memory.set") == len(keys)
    assert "memory.bulk_set" not in _audit_events(ch_client, single)

    versions = {k: _versions(url, writer, batched, k) for k in keys}
    assert f"0 written, {len(keys)} unchanged, 0 failed" in sync(batched)
    assert {k: _versions(url, writer, batched, k) for k in keys} == versions
    assert _audit_events(ch_client, batched) == events


def test_a_batch_under_a_review_rule_lands_as_proposals_and_a_blacklisted_concept_is_refused_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """Fails when a batch stores, as served rows, concepts a memory.set of each would
    store as proposals, or when one blacklisted concept in a batch fails the concepts
    sent with it or is stored."""
    from server.settings import settings

    url = control_plane_url
    tag = uuid.uuid4().hex[:6]
    reviewed, guarded = f"okf-review-{tag}", f"okf-guard-{tag}"
    writer = mint_test_token(org=DST_ORG, namespaces=[reviewed, guarded], subject="okf-sync-writer")
    admin = mint_test_token(org=DST_ORG, namespaces=[guarded], roles=["admin"], subject="okf-admin")
    keys = [f"lesson-{i}" for i in range(5)]

    def sync(ns: str, bundle: Path, rc: int = 0) -> str:
        to = ["--org", DST_ORG, "--namespace", ns, "--agent", "okf-sync", "--no-evidence"]
        return _loom(url, writer, "import", str(bundle), *to, rc=rc)

    require_independent_review(ch_client, DST_ORG, reviewed)
    lessons = [_concept(k, text) for k, text in zip(keys, _LESSONS, strict=True)]
    plain = _written_bundle(tmp_path / "plain", lessons)
    out = sync(reviewed, plain)
    assert "0 written, 5 stored as proposals, 0 unchanged, 0 failed" in out
    assert "5 writes are stored as proposals" in out
    assert {row["status"] for row in _copies(url, writer, reviewed, keys).values()} == {"proposed"}
    assert _audit_events(ch_client, reviewed).get("memory.bulk_set") == 1
    again = sync(reviewed, plain)
    assert "0 written, 5 unchanged, 0 failed" in again
    assert "5 writes are stored as proposals" in again

    banned = {"pattern": "zq-banned-phrase", "pattern_type": "substring", "scope": "namespace"}
    _op(url, admin, DST_ORG, "blacklist.add", {"namespace": guarded, **banned, "reason": "consent"})
    time.sleep(settings.blacklist_version_check_interval_seconds + 0.5)
    lessons[2] = _concept("lesson-2", "Nobody stores the zq-banned-phrase in this namespace.")
    out = sync(guarded, _written_bundle(tmp_path / "banned", lessons), rc=1)
    assert "4 written, 0 unchanged, 1 failed" in out
    assert "✗ semantic/lesson-2.md: memory.set → HTTP 422 BLACKLISTED" in out
    assert sorted(_copies(url, writer, guarded, keys)) == [k for k in keys if k != "lesson-2"]
    # The batch that held the refused concept stored the other three.
    assert _audit_events(ch_client, guarded).get("memory.bulk_set") == 1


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
