"""The audit rows of a bot's labelled writes, over HTTP: a `memory.set` and a
`knowledge.upsert` derived from a restricted read are stored in the target's derived
shadow, and their audit rows, filed under the target, are listed by `audit.list`, a
namespace snapshot's audit tail and `erasure.export` only to a reader of every namespace
the writes came from, with no subject naming the shadow or the label. A reader of the target
alone lists the target's own rows and none of the labelled writes' (docs/architecture/labels.md).
The bot's revoke of an attestation its row does not hold, which writes nothing, and its
deletes of those rows are listed the same way, and a plain writer's write or delete of a
key or address that also holds a version hidden from it is listed to every reader of the
target, as it would be with no such version. The target's request ledger, exported to an
admin of the target alone, holds the rows of the bot's requests, a replay of a keyed write
among them, with no argument, and the plain writer's rows with their keys. A stewardship
assign of a memory or a document a labelled write moved into the shadow is listed only to a
reader of its label, and the document is no stewardship item to a reader of the target alone.

Skips without LOOM_BASE_URL.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, unique_org

SHADOW = "~derived"
VALUE = "The r1 incident review names three follow-ups for the platform team."
OWN_VALUE = "The platform team tracks each incident review follow-up on one board."
URI = "notes/review.md"
BLOCK = "handoff-notes"


class _World:
    def __init__(self, base: str, mint: Any) -> None:
        if not auth_on_sync(base):  # an auth-off server records no read and labels no write
            pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
        tag = uuid.uuid4().hex[:6]
        self.base, self.mint = base, mint
        self.org = unique_org("label-audit")
        self.r1, self.c = f"r1-{tag}", f"c-{tag}"

    def token(self, *namespaces: str, role: str = "writer") -> str:
        name = f"sa:label-audit-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), roles=[role], subject=name))

    def send(
        self, token: str, op: str, body: dict[str, Any], run: str = "", key: str = ""
    ) -> httpx.Response:
        """The answer to `op`, sent in `run` and under the idempotency `key` when given."""
        headers = {"Authorization": f"Bearer {token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        if key:
            headers["Idempotency-Key"] = key
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            return c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)

    def ok(self, token: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
        r = self.send(token, op, body, run)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        assert SHADOW not in r.text and "row_labels" not in r.text, f"{op}: {r.text[:400]}"
        return dict(r.json())

    def audit(self, token: str) -> list[dict[str, Any]]:
        """The subjects of the target's audit rows the caller lists, oldest last."""
        out = self.ok(token, "audit.list", {"namespace": self.c, "limit": 200})
        return [json.loads(r["subject"]) | {"event": r["event_type"]} for r in out["rows"]]

    def ledger(self) -> list[dict[str, Any]]:
        """The target's request ledger rows, as `erasure.export` serves them to an admin of
        the target alone."""
        export = {"scope_type": "namespace", "scope_value": self.c, "requester": "audit-check"}
        out = self.ok(self.token(self.c, role="admin"), "erasure.export", export)
        return [dict(r) for r in out["agent_events"]["rows"]]

    def labelled(
        self, x: str, *keys: str, uris: tuple[str, ...] = (), blocks: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        """Bot `x`'s writes of `keys`, `uris` and working-memory `blocks` into the target in
        one run that read r1, so each is stored in the target's derived shadow; the last
        key's `memory.set` answer. The run is kept in `run`."""
        # r1's row is content from outside Loom, written by a token of its own that read
        # nothing: `x` may have read the target already, and its `labels: []` is then refused.
        self.ok(
            self.token(self.r1),
            "memory.set",
            {
                "namespace": self.r1,
                "agent": "x",
                "memory_key": "incident",
                "value": VALUE,
                "labels": [],
            },
        )
        run = self.run = f"run-{uuid.uuid4().hex[:10]}"
        begin = {"namespace": self.c, "agent": "x", "run_id": run, "goal": "summarise"}
        self.ok(x, "run.begin", begin)
        read = {"namespace": self.r1, "agent": "x", "memory_key": "incident"}
        assert self.ok(x, "memory.get", read, run)["found"] is True
        stored: dict[str, Any] = {}
        for i, key in enumerate(keys):
            # A value of its own: a second key with the same value would be a duplicate.
            value = VALUE if i == 0 else f"{VALUE} Follow-up {i} is owned by team {key}."
            body = {"namespace": self.c, "agent": "x", "memory_key": key, "value": value}
            stored = self.ok(x, "memory.set", body, run)
            assert stored["input_namespaces"] == [self.r1], stored
        for uri in uris:
            body = {"namespace": self.c, "source_uri": uri, "content": VALUE}
            doc = self.ok(x, "knowledge.upsert", body, run)
            assert doc["input_namespaces"] == [self.r1], doc
        for block in blocks:
            body = {"namespace": self.c, "agent": "x", "block_key": block, "content": VALUE}
            note = self.ok(x, "working_memory.set", body, run)
            assert note["input_namespaces"] == [self.r1], note
        # Another web process reads the new label set once it adopts the change.
        acl_change_adopted()
        return stored


def _names(subjects: list[dict[str, Any]], *marks: str) -> bool:
    """Whether any subject names one of `marks` (a key, an id, a hash or a URI)."""
    text = json.dumps(subjects)
    return any(m in text for m in marks)


def _ledger_of(rows: list[dict[str, Any]], operation: str) -> list[dict[str, Any]]:
    """The `args` of each ledger row of `operation`."""
    return [dict(r.get("args") or {}) for r in rows if r["operation"] == operation]


@pytest.mark.slow
def test_the_audit_rows_of_a_labelled_write_go_only_to_its_readers(
    control_plane_url: str, mint_test_token: Any
) -> None:
    w = _World(control_plane_url, mint_test_token)
    x = w.token(w.r1, w.c)
    stored = w.labelled(x, "summary", uris=(URI,), blocks=(BLOCK,))
    own = {"namespace": w.c, "agent": "x", "memory_key": "board", "value": OWN_VALUE, "labels": []}
    w.ok(w.token(w.c), "memory.set", own)
    # A keyed labelled write, sent again: the replay runs no handler, and its ledger row
    # keeps no argument, as the first call's row keeps none.
    keyed = {
        "namespace": w.c,
        "agent": "x",
        "memory_key": "owners",
        "value": f"{VALUE} The board owner closes each one by the next review.",
    }
    idem = str(uuid.uuid4())
    first = w.send(x, "memory.set", keyed, w.run, key=idem)
    assert first.status_code == 200, first.text[:400]

    def replayed() -> bool:
        again = w.send(x, "memory.set", keyed, w.run, key=idem)
        return again.status_code == 200 and again.headers.get("X-Idempotent-Replay") == "true"

    wait_until(replayed, max_wait=30.0, description="the keyed write replayed")
    marks = (
        "summary",
        "owners",
        URI,
        str(stored["memory_id"]),
        str(first.json()["memory_id"]),
        str(stored.get("content_sha256") or URI),
    )

    # A reader of both lists the labelled writes' rows, without their labels.
    both = w.token(w.c, w.r1, role="viewer")
    read = w.ok(both, "memory.get", {"namespace": w.c, "agent": "x", "memory_key": "summary"})
    assert read["found"] is True, read

    def listed() -> bool:
        subjects = w.audit(both)
        keys = {(s["event"], s.get("memory_key") or s.get("source_uri")) for s in subjects}
        return {
            ("memory.set", "summary"),
            ("knowledge.upsert", URI),
            ("memory.set", "board"),
        } <= keys

    wait_until(listed, max_wait=60.0, description="the writes' audit rows listed")

    # A reader of the target alone lists the target's own row and none of theirs.
    alone = w.audit(w.token(w.c, role="viewer"))
    assert any(s.get("memory_key") == "board" for s in alone), alone
    assert not _names(alone, *marks), alone

    # So does the audit tail of the target's snapshot, for an admin of the target alone.
    snapshot = w.ok(w.token(w.c, role="admin"), "namespace.snapshot", {"namespace": w.c})
    tail = [json.loads(a["subject_json"]) for a in snapshot["audit_tail"]]
    assert any(s.get("memory_key") == "board" for s in tail), tail
    assert not _names(tail, *marks), tail

    # And an export of the target: an admin of both is served the rows, one of the target
    # alone is not.
    export = {"scope_type": "namespace", "scope_value": w.c, "requester": "audit-check"}
    rows = w.ok(w.token(w.c, w.r1, role="admin"), "erasure.export", export)["audit_log"]["rows"]
    served = [json.loads(r["subject"]) for r in rows]
    assert _names(served, "summary") and _names(served, URI), served
    out = w.ok(w.token(w.c, role="admin"), "erasure.export", export)
    exported = [json.loads(r["subject"]) for r in out["audit_log"]["rows"]]
    assert any(s.get("memory_key") == "board" for s in exported), exported
    assert not _names(exported, *marks), exported
    assert out["counts"]["audit_log"] == len(exported)

    # The request ledger of the target names none of the labelled rows either: the rows of
    # the requests that wrote or read them, and of the replay, keep no argument and say
    # so, while the plain write keeps its key.
    def replay_listed() -> bool:
        sets = _ledger_of(w.ledger(), "memory.set")
        return any(a.get("out_idempotent_replay") == "replayed" for a in sets) and any(
            a.get("memory_key") == "board" for a in sets
        )

    wait_until(replay_listed, max_wait=60.0, description="the replay's ledger row exported")
    ledger = w.ledger()
    written = {"memory.set", "knowledge.upsert", "memory.get", "working_memory.set"}
    assert written <= {r["operation"] for r in ledger}, ledger
    assert not _names(ledger, *marks, BLOCK), json.dumps(
        [r for r in ledger if _names([r], *marks, BLOCK)]
    )
    replays = [a for a in _ledger_of(ledger, "memory.set") if a.get("out_idempotent_replay")]
    assert replays and all(a.get("args_withheld") == "true" for a in replays), replays
    for op in written:
        withheld = [a for a in _ledger_of(ledger, op) if a.get("args_withheld") == "true"]
        assert withheld, (op, ledger)


def _named_by(subjects: list[dict[str, Any]], event: str, mark: str) -> bool:
    """Whether a listed row of `event` names `mark`."""
    return _names([s for s in subjects if s["event"] == event], mark)


@pytest.mark.slow
def test_a_bots_delete_of_a_labelled_row_goes_only_to_its_readers(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The bot's `memory.verify` revoke of its labelled key, which has no attestation and
    so writes nothing, then its `memory.delete` and `knowledge.delete` of the key and its
    document and its `working_memory.delete` of its block: a reader of both namespaces
    lists their audit rows, a reader of the target alone lists none of them, and the
    ledger rows of the four calls, exported to an admin of the target alone, name
    nothing."""
    w = _World(control_plane_url, mint_test_token)
    x = w.token(w.r1, w.c)
    stored = w.labelled(x, "summary", uris=(URI,), blocks=(BLOCK,))
    revoke = {"namespace": w.c, "agent": "x", "memory_key": "summary", "revoke": True}
    assert w.ok(x, "memory.verify", revoke)["changed"] is False
    gone = w.ok(x, "memory.delete", {"namespace": w.c, "agent": "x", "memory_key": "summary"})
    assert gone["tombstoned"] is True, gone
    assert w.ok(x, "knowledge.delete", {"namespace": w.c, "source_uri": URI})["deleted"] is True
    block = {"namespace": w.c, "agent": "x", "block_key": BLOCK}
    assert w.ok(x, "working_memory.delete", block)["deleted"] is True
    both = w.token(w.c, w.r1, role="viewer")

    def listed() -> bool:
        subjects = w.audit(both)
        return (
            _named_by(subjects, "memory.verify", "summary")
            and _named_by(subjects, "memory.delete", "summary")
            and _named_by(subjects, "knowledge.delete", URI)
        )

    wait_until(listed, max_wait=60.0, description="the revoke's and deletes' audit rows listed")
    alone = w.audit(w.token(w.c, role="viewer"))
    assert not _named_by(alone, "memory.verify", "summary"), alone
    assert not _named_by(alone, "memory.delete", "summary"), alone
    assert not _named_by(alone, "knowledge.delete", URI), alone
    assert not _names(alone, "summary", URI), alone

    removals = ("memory.verify", "memory.delete", "knowledge.delete", "working_memory.delete")

    def ledger_listed() -> bool:
        ledger = w.ledger()
        return all(_ledger_of(ledger, op) for op in removals)

    wait_until(ledger_listed, max_wait=60.0, description="the removals' ledger rows exported")
    ledger = [r for r in w.ledger() if r["operation"] in removals]
    assert not _names(ledger, "summary", URI, BLOCK, str(stored["memory_id"])), ledger
    assert all(dict(r.get("args") or {}).get("args_withheld") == "true" for r in ledger), ledger


@pytest.mark.slow
def test_a_write_or_delete_over_a_hidden_version_is_listed_to_the_targets_readers(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A writer of the target alone writes `plan` over the bot's labelled version and then
    deletes it, and deletes `draft` and a document, which hold only versions it is not
    served. Each write and delete removes those versions unannounced, so the writer and an
    admin of the target alone list the writer's own audit rows, as with no such version."""
    w = _World(control_plane_url, mint_test_token)
    x = w.token(w.r1, w.c)
    hidden_uri = "notes/hidden.md"
    w.labelled(x, "plan", "draft", uris=(hidden_uri,))
    p = w.token(w.c)
    key = {"namespace": w.c, "agent": "x"}
    w.ok(p, "memory.set", {**key, "memory_key": "plan", "value": OWN_VALUE, "labels": []})
    assert w.ok(p, "memory.delete", {**key, "memory_key": "plan"})["tombstoned"] is True
    assert w.ok(p, "memory.delete", {**key, "memory_key": "draft"})["tombstoned"] is False
    w.ok(p, "knowledge.delete", {"namespace": w.c, "source_uri": hidden_uri})
    expected = (
        ("memory.set", "plan"),
        ("memory.delete", "plan"),
        ("memory.delete", "draft"),
        ("knowledge.delete", hidden_uri),
    )

    def listed_to(token: str) -> bool:
        subjects = w.audit(token)
        return all(_named_by(subjects, event, mark) for event, mark in expected)

    for reader in (p, w.token(w.c, role="admin")):
        wait_until(
            lambda reader=reader: listed_to(reader),
            max_wait=60.0,
            description="the writer's own audit rows listed",
        )

    # The writer's ledger rows keep their keys and its document's address, as they would
    # with no hidden version.
    def ledger_listed() -> bool:
        ledger = w.ledger()
        return all(
            any(mark in a.values() for a in _ledger_of(ledger, event)) for event, mark in expected
        )

    wait_until(ledger_listed, max_wait=60.0, description="the writer's own ledger rows exported")


@pytest.mark.slow
def test_a_stewardship_assign_of_a_memory_moved_to_the_shadow_goes_only_to_its_readers(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """An admin of the target puts `summary` under stewardship while every reader of the
    target reads it, and the bot then writes it again in a run that read r1, which stores
    it in the target's derived shadow. An admin of both changes its interval: the audit
    row of that change, which names the key, is listed to a reader of both and to no
    reader of the target alone, whom `memory.get` answers `found: false`, under either
    authority (under Postgres the item reads `missing`, and the assign still writes)."""
    w = _World(control_plane_url, mint_test_token)
    x = w.token(w.r1, w.c)
    key = {"namespace": w.c, "agent": "x", "memory_key": "summary"}
    w.ok(x, "memory.set", {**key, "value": OWN_VALUE, "labels": []})
    target = {"namespace": w.c, "target_kind": "memory", "target_key": "summary", "agent": "x"}
    w.ok(w.token(w.c, role="admin"), "stewardship.assign", {**target, "review_every_days": 90})
    w.labelled(x, "summary")
    alone = w.token(w.c, role="viewer")
    assert w.ok(alone, "memory.get", key)["found"] is False
    changed = w.ok(
        w.token(w.c, w.r1, role="admin"),
        "stewardship.assign",
        {**target, "review_every_days": 60},
    )
    assert changed["changed"] is True, changed

    def assigns(token: str) -> list[int]:
        return [
            int(s["review_every_days"])
            for s in w.audit(token)
            if s["event"] == "stewardship.assign" and s.get("target_key") == "summary"
        ]

    both = w.token(w.c, w.r1, role="viewer")
    wait_until(
        lambda: sorted(assigns(both)) == [60, 90],
        max_wait=60.0,
        description="both assigns' audit rows listed",
    )
    assert assigns(alone) == [90], w.audit(alone)


@pytest.mark.slow
def test_a_document_moved_to_the_shadow_is_named_only_to_its_readers_by_stewardship(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """An admin of the target puts a document under stewardship while every reader of the
    target reads it, and the bot then writes it again in a run that read r1, which stores
    it in the target's derived shadow and deletes its row under the target with a
    tombstone that carries that row's own label. A reader of the target alone, whom
    `knowledge.get` answers `found: false`, is listed no item of it and `stewardship.get`
    answers `found: false`; a reader of both reads it `missing`, since stewardship reads a
    document's head under the target alone. An admin of both changes its interval: the
    audit row of that change, which names the address, is listed to a reader of both and
    to no reader of the target alone, under either authority."""
    w = _World(control_plane_url, mint_test_token)
    x = w.token(w.r1, w.c)
    # Content from outside Loom, which every reader of the target reads.
    plain = {"namespace": w.c, "source_uri": URI, "content": OWN_VALUE, "labels": []}
    w.ok(x, "knowledge.upsert", plain)
    target = {"namespace": w.c, "target_kind": "document", "target_key": URI}
    w.ok(w.token(w.c, role="admin"), "stewardship.assign", {**target, "review_every_days": 90})
    w.labelled(x, uris=(URI,))
    alone = w.token(w.c, role="viewer")
    both = w.token(w.c, w.r1, role="viewer")
    assert w.ok(alone, "knowledge.get", {"namespace": w.c, "source_uri": URI})["found"] is False
    assert w.ok(alone, "stewardship.list", {"namespace": w.c})["items"] == []
    assert w.ok(alone, "stewardship.get", target)["found"] is False
    listed = w.ok(both, "stewardship.list", {"namespace": w.c})["items"]
    assert [(i["target_key"], i["state"]) for i in listed] == [(URI, "missing")], listed
    changed = w.ok(
        w.token(w.c, w.r1, role="admin"),
        "stewardship.assign",
        {**target, "review_every_days": 60},
    )
    assert changed["changed"] is True, changed

    def assigns(token: str) -> list[int]:
        return [
            int(s["review_every_days"])
            for s in w.audit(token)
            if s["event"] == "stewardship.assign" and s.get("target_key") == URI
        ]

    wait_until(
        lambda: sorted(assigns(both)) == [60, 90],
        max_wait=60.0,
        description="both assigns' audit rows listed",
    )
    assert assigns(alone) == [90], w.audit(alone)
