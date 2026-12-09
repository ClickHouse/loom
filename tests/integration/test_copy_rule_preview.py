"""`memory.copy_rule.run` against a running server and real rows: a preview names what
each selected memory would do, writes nothing, and is refused to a caller who cannot
read the rule's source.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import hashlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import acl_change_adopted, wait_until  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

# A latency reading (`budget_violation`) is the transport's row for any slow call, not
# something an op writes.
_COUNTS = {
    "memory": "SELECT count() FROM loom.memory WHERE org = {org:String}",
    "refusals": "SELECT count() FROM loom.memory_refusals WHERE org = {org:String}",
    "events": (
        "SELECT count() FROM loom.events WHERE org = {org:String} AND kind != 'budget_violation'"
    ),
}
_AUDIT = (
    "SELECT namespace, subject FROM loom.audit_log "
    "WHERE org = {org:String} AND event_type = 'memory.copy_rule.run'"
)


def person(org: str, namespaces: list[str], subject: str, role: str = "writer") -> str:
    """A token of a signed-in person, which a copy rule's owner must be."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=[role],
        ttl_seconds=600,
        is_service_account=False,
    )


def post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _counts(ch_client: Any, org: str) -> dict[str, int]:
    return {
        name: int(ch_client.query(sql, parameters={"org": org}).result_rows[0][0])
        for name, sql in _COUNTS.items()
    }


class _Pair:
    """A destination and a source namespace of one fresh org, a person who writes both,
    and a rule that selects the source's memories tagged `share`."""

    def __init__(self, base: str) -> None:
        self.base, tag = base, uuid.uuid4().hex[:6]
        self.org = unique_org("copy-preview")
        self.team, self.source = f"team-{tag}", f"notes-{tag}"
        self.alice = person(self.org, [self.team, self.source], "alice")
        self.scope = {"org": self.org, "namespace": self.team}
        self.conditions = {"tags_all": ["share"]}

    def write(self, key: str, value: str, **over: Any) -> dict[str, Any]:
        """A memory tagged `share` in the source, under the agent `w`."""
        body = {
            "org": self.org,
            "namespace": self.source,
            "agent": "w",
            "memory_key": key,
            "value": value,
            "tags": ["share"],
        }
        return ok(self.base, self.alice, "memory.set", {**body, **over})

    def save_rule(self) -> None:
        rule = {"rule_id": "shared", "from_namespace": self.source, "conditions": self.conditions}
        ok(self.base, self.alice, "memory.copy_rule.set", {**self.scope, **rule})

    def copy(self, key: str) -> str:
        """Copy the source's `key` into the destination by hand; the copy's id."""
        body = {
            "from_org": self.org,
            "from_namespace": self.source,
            "memory_key": key,
            "to_namespace": self.team,
        }
        return str(ok(self.base, self.alice, "memory.copy_to", body)["target_memory_id"])

    def run(self, token: str | None = None, **over: Any) -> httpx.Response:
        body = {**self.scope, "rule_id": "shared", **over}
        return post(self.base, token or self.alice, "memory.copy_rule.run", body)


def test_a_preview_names_each_outcome(control_plane_url: str) -> None:
    """Real rows for a new match, a hand copy already there, a hand copy since deleted,
    an edited source and a key another row holds."""
    pair = _Pair(control_plane_url)
    texts = {
        "share/new": "the staging cluster drains before a deploy",
        "share/copied": "invoices close on the last business day",
        "share/removed": "the legacy importer runs every sunday night",
        "share/edited": "support rotates on mondays",
        "share/taken": "the office wifi password changes each quarter",
    }
    ids = {key: str(pair.write(key, text)["memory_id"]) for key, text in texts.items()}
    pair.write("other/untagged", "this memory carries no tag the rule names", tags=[])
    pair.save_rule()
    copies = {key: pair.copy(key) for key in ("share/copied", "share/removed", "share/edited")}
    at_copy = {"agent": "-", "memory_key": "share/removed"}
    assert ok(control_plane_url, pair.alice, "memory.delete", {**pair.scope, **at_copy})[
        "tombstoned"
    ]
    edited = pair.write("share/edited", "support rotates on tuesdays")
    assert str(edited["memory_id"]) == ids["share/edited"]
    taken = {"agent": "planner", "memory_key": "share/taken", "value": "a note of the planner's"}
    ok(control_plane_url, pair.alice, "memory.set", {**pair.scope, **taken})

    r = pair.run()
    assert r.status_code == 200, r.text
    out = r.json()
    rows = {row["memory_key"]: row for row in out.pop("rows")}
    assert out == {
        "rule_id": "shared",
        "revision": 1,
        "from_namespace": pair.source,
        "conditions_sha256": hashlib.sha256(b'{"tags_all":["share"]}').hexdigest(),
        "matched": 5,
        "would_apply": 1,
        "noop": 1,
        "refused": 2,
        "already_copied": 1,
        "truncated": False,
        "reasons": {"diverged": 1, "removed": 1, "collision": 1},
        "dry_run": True,
        "applied": 0,
        "failed": 0,
        "pending": 0,
        "source_counts": "served",
        "outcome": None,
        "reason": None,
    }
    # The copy already there is counted and not listed; the rest are in key order.
    assert list(rows) == ["share/edited", "share/new", "share/removed", "share/taken"]
    assert {key: (row["status"], row["reason"]) for key, row in rows.items()} == {
        "share/edited": ("noop", "diverged"),
        "share/new": ("would_apply", ""),
        "share/removed": ("refused", "removed"),
        "share/taken": ("refused", "collision"),
    }
    for key, row in rows.items():
        assert (row["agent"], row["session_id"], row["memory_id"]) == ("w", "-", ids[key])
        assert row["target_memory_id"] == copies.get(key, "")
        assert len(row["content_sha256"]) == 64
    # No memory text is in the answer.
    for text in (*texts.values(), "tuesdays", "planner's"):
        assert text not in r.text


def test_a_preview_writes_no_memory_row_refusal_or_event(
    control_plane_url: str, ch_client: Any
) -> None:
    """The row counts of `loom.memory`, `loom.memory_refusals` and `loom.events` after a
    preview and one sentinel write are the counts before plus the sentinel's one memory
    row, so a store that had dropped every write could not pass."""
    pair = _Pair(control_plane_url)
    pair.write("share/first", "the build cache is cleared on fridays")
    pair.write("share/second", "the pager escalates after ten minutes")
    pair.copy("share/second")
    pair.save_rule()
    before = _counts(ch_client, pair.org)
    assert before["memory"] == 3

    r = pair.run()
    assert r.status_code == 200, r.text
    answer = r.json()
    assert (answer["matched"], answer["would_apply"], answer["already_copied"]) == (2, 1, 1)

    sentinel = {"agent": "w", "memory_key": "sentinel", "value": "written after the preview"}
    ok(control_plane_url, pair.alice, "memory.set", {**pair.scope, **sentinel})
    wait_until(
        lambda: _counts(ch_client, pair.org)["memory"] > before["memory"],
        description="the sentinel row",
    )
    assert _counts(ch_client, pair.org) == {**before, "memory": before["memory"] + 1}

    # One audit row in the destination: the counts, and no key, id or hash of a memory.
    wait_until(
        lambda: len(ch_client.query(_AUDIT, parameters={"org": pair.org}).result_rows) >= 1,
        description="the audit row",
    )
    [(namespace, subject)] = ch_client.query(_AUDIT, parameters={"org": pair.org}).result_rows
    assert namespace == pair.team
    assert json.loads(subject) == {
        "rule_id": "shared",
        "revision": 1,
        "conditions_sha256": answer["conditions_sha256"],
        "from_namespace": pair.source,
        "dry_run": True,
        "matched": 2,
        "would_apply": 1,
        "applied": 0,
        "failed": 0,
        "noop": 0,
        "refused": 0,
        "already_copied": 1,
        "pending": 0,
        "truncated": False,
        "reasons": {},
        "applied_rows": [],
    }
    [row] = answer["rows"]
    for value in (row["memory_key"], row["memory_id"], row["content_sha256"]):
        assert value and value not in subject


def test_a_caller_who_cannot_read_the_source_gets_403_and_no_counts(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A writer of the destination with no role on the source learns no count, and a
    viewer of the destination is refused by the role."""
    pair = _Pair(control_plane_url)
    pair.write("share/payroll", "payroll runs on the twenty-fifth")
    pair.save_rule()
    assert pair.run().json()["matched"] == 1

    writer = mint_test_token(
        org=pair.org, namespaces=[pair.team], roles=["admin", "writer"], subject="sa:feeder"
    )
    r = pair.run(writer)
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT"), r.text
    assert set(r.json()) == {"detail"}
    for leaked in ("matched", "would_apply", "share/payroll", "payroll runs"):
        assert leaked not in r.text
    # The refusal is the same when the source holds nothing the rule selects.
    empty = _Pair(control_plane_url)
    empty.save_rule()
    other = mint_test_token(
        org=empty.org, namespaces=[empty.team], roles=["admin", "writer"], subject="sa:feeder"
    )
    again = empty.run(other).json()["detail"]["message"]
    assert (
        again.replace(empty.org, pair.org).replace(empty.source, pair.source)
        == (r.json()["detail"]["message"])
    )

    viewer = mint_test_token(
        org=pair.org, namespaces=[pair.team, pair.source], roles=["viewer"], subject="sa:reader"
    )
    assert pair.run(viewer).status_code == 403


def test_a_revoked_source_grant_stops_the_preview(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The source is checked on every call: a preview that worked under a grant is
    refused once the grant is revoked, with the rule and the token unchanged."""
    pair = _Pair(control_plane_url)
    pair.write("share/roster", "the on-call roster is published on thursdays")
    pair.save_rule()
    admin = mint_test_token(org=pair.org, namespaces=["*"], roles=["org_admin"], subject="boss")
    source = {"org": pair.org, "namespace": pair.source}
    registered = {**source, "owner_email": "boss", "visibility": "public"}
    ok(control_plane_url, admin, "namespace.register", {**registered, "join_policy": "approval"})
    ok(control_plane_url, admin, "grants.create", {**source, "subject": "alice", "role": "viewer"})
    acl_change_adopted()
    assert pair.run().json()["matched"] == 1

    assert ok(control_plane_url, admin, "grants.revoke", {**source, "subject": "alice"})["revoked"]
    acl_change_adopted()
    r = pair.run()
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT"), r.text
    assert "matched" not in r.text


def test_the_preview_runs_through_loom_call(
    control_plane_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from loom import cli

    pair = _Pair(control_plane_url)
    pair.write("share/a", "backups are verified each morning")
    pair.write("share/b", "the staging database is refreshed weekly")
    pair.save_rule()
    monkeypatch.setenv("LOOM_API_KEY", pair.alice)
    capsys.readouterr()
    argv = ["call", "memory.copy_rule.run", "rule_id=shared", "limit:=1"]
    scope = ["--org", pair.org, "--namespace", pair.team, "--server", control_plane_url]
    assert cli.main([*argv, *scope]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["matched"], out["would_apply"], out["truncated"]) == (2, 2, False)
    assert [(row["memory_key"], row["status"]) for row in out["rows"]] == [
        ("share/a", "would_apply")
    ]
    assert out == pair.run(limit=1).json()
