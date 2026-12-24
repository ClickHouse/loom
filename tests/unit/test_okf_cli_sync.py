"""`loom import` on a schedule: an unchanged concept or edge is skipped (re-sending
it would count as a reinforcement), a changed or new one is written, and `--prune`
deletes only the rows an earlier import wrote, and retracts only its own row of a link an
earlier import wrote between them, from a bundle that is a complete export."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shlex
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.cli import okf as cli_okf
from server.core.errors import AuthInsufficientError, LoomServerError, OverloadedError
from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemoryGetOutput, _MemoryListEntry
from server.memory.app import pin_guard
from server.memory.domain import okf_bundle as okf
from server.memory.domain import okf_evidence as okf_ev
from server.memory.domain import okf_lint
from server.memory.domain.delete_marks import set_aside_trace
from server.memory.domain.edge_relations import canonical_edge
from server.memory.domain.files import files_for_set
from server.memory.domain.graph_quality import canonical_entities
from server.memory.domain.procedural_contract import RETYPE_TAG, retype_for
from server.memory.domain.proposal_review import enforce_review
from server.memory.domain.record_kinds import carry_state
from server.memory.domain.review_policy import SET_ADVISORY
from server.memory.store import refusals
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit.cli_notes import NOTED, in_calls, okf_client_over, run_notes_of
from tests.unit.login_session import empty_home

_NOW = datetime(2026, 9, 1, tzinfo=UTC)
_CLOCK = datetime(2026, 9, 1, 12)  # what the expiry tests pin `_now` to


def _token(**claims: Any) -> str:
    """An unsigned token the CLI reads claims from."""
    body = {"sub": "okf-sync", "sa": True, "org": "token-org", **claims}
    return "e30." + base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=") + ".x"


# _ACTOR is the actor these claims give.
_TOKEN = _token()
_ACTOR = "process:okf-sync"


def _entry(key: str, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"{key} fails when the part count passes 300.",
        "tags": ["lesson"],
        "agent": "writer-a",
        "namespace": "src",
        "created_at": "2026-09-01T10:00:00",
        "valid_at": "2026-08-30T08:00:00",
        "status": "active",
        "confidence": 1.0,
        "entities": ["MergeTree"],
    }
    base.update(over)
    return base


def _bundle(
    root: Path,
    entries: list[dict[str, Any]],
    edges: list[dict[str, Any]] | None = None,
    complete: bool = True,
    links_complete: bool = True,
) -> Path:
    """The bundle an export of `entries` and `edges` writes: one that read every row and
    every typed link, unless told otherwise."""
    files = okf.plan_bundle(
        entries,
        namespace="src",
        exported_at=_NOW,
        edges=edges,
        complete=complete,
        links_complete=links_complete,
    )
    cli_okf._write_bundle(root, files)
    return root


# A procedure body: memory.set stores it under the procedural type it declares.
_STEPS = {"situation": "the queue stalls", "steps": ["drain the queue", "restart the worker"]}


def _refusal(op: str, status: int, error: LoomServerError) -> cli_okf._OpRefused:
    """What the client raises for the server's `error`, answered with `status`."""
    raw = json.dumps({"detail": error.to_detail()}).encode()
    return cli_okf._OpRefused(f"{op} → {cli_okf.error_line(status, '', raw)}", raw)


def _forgotten(op: str) -> cli_okf._OpRefused:
    """What the client raises for the server's refusal of a text deleted there."""
    return _refusal(op, 422, refusals._refused())


def _no_such_field(op: str, key: str) -> cli_okf._OpRefused:
    """What the client raises for the answer of a server whose `op` has no field `key`
    and reads it as a misspelling of one it has: 422 `UNKNOWN_ARGUMENT`, nothing written,
    in the words the transport answers."""
    declared = OPERATIONS_BY_NAME[op]
    known = sorted(f for f in declared.input_model.model_fields if f != key)
    block = {"ignored_args": [key], "did_you_mean": {key: arg_check.closest_field(key, known)}}
    detail = arg_check.refusal(declared, block)
    assert detail is not None
    raw = json.dumps({"detail": detail}).encode()
    return cli_okf._OpRefused(f"{op} → {cli_okf.error_line(422, '', raw)}", raw)


class _FakeLoom:
    """The ops the import calls, storing rows the way memory.set does."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}  # (agent, session, key)
        # Each author's live row of an edge, as memory.link keeps them: (from_key, to_key,
        # relation, author) → the row's explanation. An edge is live while any row of it is.
        self.link_rows: dict[tuple[str, str, str, str], str] = {}
        # The subject of the calling token: the author of the links it writes.
        self.author = "okf-sync"
        # False for a server a release behind: it does not know `own`, so it names the
        # field in `ignored_args` and lists every author's edges.
        self.knows_own = True
        # More keys on an edge page's answer: `degraded`, or `has_more` with no cursor.
        self.edge_page: dict[str, Any] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.version = 0
        # A server whose memory.delete_version has no `withdraw_version`: it refuses a
        # delete that carries the field and writes nothing.
        self.older_server = False
        # Keys bulk_get answers with another row (`resolved_from`), as for a chunk id whose
        # row is gone.
        self.answered_by_another: set[str] = set()
        # Raw chunks and session digests memory.export_evidence serves, and whether the
        # digests go past the one call the server answers.
        self.chunks: list[dict[str, Any]] = []
        self.digests: list[dict[str, Any]] = []
        self.more_digests = False
        # The actor memory.set stamps: none on a server without sign-in.
        self.actor = _ACTOR
        # The texts deleted here, which memory.set refuses from then on. A version
        # withdrawn (`withdraw_version`) adds none.
        self.refused: set[str] = set()
        # A namespace under a review rule: memory.set stores a write as a proposal, which
        # memory.list serves only to a call that asks for proposals. Without the rule it
        # stores a proposal only for a write that asks (`proposed`), and refuses any other
        # write over a pending or rejected proposal.
        self.reviewed = False
        # False for a server a release behind: a chunk or digest that holds a refused
        # text fails its whole memory.import_evidence call, where this one leaves it out.
        self.drops_refused_evidence = True
        # The (session_id, chunk_index) of each chunk memory.import_evidence wrote.
        self.evidence_written: list[tuple[str, int]] = []

    @property
    def edges(self) -> list[dict[str, str]]:
        """Each live edge once, whatever its authors."""
        live = dict.fromkeys(row[:3] for row in self.link_rows)
        return [{"from_key": f, "to_key": t, "relation": r} for f, t, r in live]

    def link(self, from_key: str, to_key: str, relation: str, *, author: str, why: str) -> None:
        """`author`'s row of an edge, as a memory.link of that token wrote it."""
        self.link_rows[(from_key, to_key, relation, author)] = why

    def _edge_page(self, body: dict[str, Any]) -> dict[str, Any]:
        """`kind=edges`: each live edge once with the explanation of its row written last,
        or, under `own`, the caller's rows alone, which the answer then says."""
        own = bool(body.get("own")) and self.knows_own
        rows: dict[tuple[str, str, str], str] = {}
        for (f, t, r, author), why in self.link_rows.items():
            if not own or author == self.author:
                rows[(f, t, r)] = why
        edges = [
            {"from_key": f, "to_key": t, "relation": r, "explanation": why}
            for (f, t, r), why in rows.items()
        ]
        told = {"own": True} if own else {"ignored_args": ["own"]} if body.get("own") else {}
        return {"edges": edges, "has_more": False, **told, **self.edge_page}

    def put(self, agent: str, key: str, session_id: str = "-", **row: Any) -> None:
        self.version += 1
        self.rows[(agent, session_id, key)] = {
            "memory_key": key,
            "session_id": session_id,
            "agent": agent,
            "user_id": "-",
            "version": self.version,
            **row,
        }

    def decide(self, key: str, decision: str) -> None:
        """A review's decision on the proposal the import holds at `key`, as
        memory.proposal_decide stores it: a version of the row with the status, which
        still requires a review unless the decision accepts it."""
        self.version += 1
        status = {"accept": "active", "reject": "rejected", "reopen": "proposed"}[decision]
        self.rows[("okf-sync", "-", key)].update(
            status=status, requires_review=decision != "accept", version=self.version
        )

    def mark_wrong(self, agent: str, key: str) -> None:
        """`memory.reject` of a served row: a version of it with the status. No review is
        owed for it, so a later write over it is stored."""
        self.version += 1
        self.rows[(agent, "-", key)].update(
            status="rejected", requires_review=False, version=self.version
        )

    async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, body))
        # The server refuses a field its answer does not have (422).
        served = {"memory.bulk_get": MemoryGetOutput, "memory.list": _MemoryListEntry}.get(op)
        if served is not None and not set(body.get("fields") or []) <= set(served.model_fields):
            raise RuntimeError(f"{op} → HTTP 422 VALIDATION_FAILED: fields")
        if op == "memory.keys":
            keys = [
                {"agent": a, "user_id": "-", "session_id": s, "memory_key": k}
                for (a, s, k) in sorted(self.rows)
                if self.rows[(a, s, k)].get("status") != "tombstoned"
            ]
            return {"keys": keys, "truncated": False}
        if op == "memory.list":
            mine = sorted(
                (
                    r
                    for (a, s, _k), r in self.rows.items()
                    if body["agent"] in ("*", a)
                    and body["session_id"] in ("*", s)
                    and (r.get("status") != "duplicate" or body.get("include_duplicates"))
                    and (r.get("status") != "proposed" or body.get("include_proposed"))
                    and r.get("status") != "rejected"  # no flag lists a rejected row
                ),
                key=lambda r: r["memory_key"],
            )
            page = mine[body["offset"] : body["offset"] + body["limit"]]
            return {
                # A high row's hash and entities are served by key only, as memory.list does.
                "entries": [_project(_listed(r), body) for r in page],
                "truncated": body["offset"] + len(page) < len(mine),
                "total": len(mine),
                "namespace_version": "1",
            }
        if op == "memory.bulk_get":
            # bulk_get always answers a row's sensitivity, empty when it has none, and
            # serves a rejected row by key, as it serves any row that is not deleted.
            got = {
                k: {"sensitivity": "", **_project(r, body)}
                for (a, s, k), r in self.rows.items()
                if k in body["memory_keys"]
                and body["agent"] in ("*", a)
                and s == body["session_id"]
            }
            for k in self.answered_by_another & set(got):
                got[k]["resolved_from"] = k
            return {"results": got}
        if op == "memory.verify":
            return {"found": True}
        if op == "memory.export_evidence" and body["kind"] == "chunks":
            return {"chunks": self.chunks, "has_more": False}
        if op == "memory.export_evidence" and body["kind"] == "digests":
            return {"digests": self.digests, "has_more": self.more_digests}
        if op == "memory.export_evidence":
            return self._edge_page(body)
        if op == "memory.set":
            if isinstance(body["value"], str) and body["value"] in self.refused:
                raise _forgotten(op)
            # A target that labels the value adds its tag, as memory.set does.
            labels = (
                ["sensitivity:medium"]
                if "@" in str(body["value"]) and "sensitivity:medium" not in body["tags"]
                else []
            )
            # A procedural write of a value that is no procedure is stored under another
            # type with a tag that says so, and the tags the server owns stay the row's own.
            retype = retype_for(body["memory_type"], body["value"])
            head = self.rows.get((body["agent"], body["session_id"], body["memory_key"])) or {}
            sent = [*body["tags"], *(retype.tags if retype else [])]
            status = "proposed" if self.reviewed or body.get("proposed") else "active"
            # A proposal's row requires a review, which only a review's decision clears.
            review = {"status": status, "requires_review": status == "proposed"}
            if head:
                # The server's check at its commit: no write but a review's serves a
                # pending or rejected proposal, or drops its review state (403).
                try:
                    enforce_review([{**head, **review}], {"head": head})
                except AuthInsufficientError as e:
                    raise _refusal(op, 403, e) from None
            self.put(
                body["agent"],
                body["memory_key"],
                body["session_id"],
                user_id=body["user_id"],
                memory_type=retype.memory_type if retype else body["memory_type"],
                confidence=body["confidence"],
                source_trace=body["source_trace"],
                value=body["value"],
                valid_at=body.get("valid_at"),
                valid_to=body.get("valid_to"),
                tags=[*carry_state(sent, head.get("tags") or []), *labels],
                **review,
                actor=self.actor,
                entities=canonical_entities(body.get("entities") or []),
                pinned=body.get("pinned", False),
                files=files_for_set(body.get("files"), body["value"], str(body["value"]), None),
                # Stored as sent: a write without one leaves the row without a source.
                source_resource_id=body.get("source_resource_id", ""),
                content_sha256=sha256_value(body["value"]),
                # The target labels a value it reads as a secret high, as memory.set does.
                sensitivity="high" if "test-secret" in str(body["value"]) else "",
                # The server derives `imported` from an okf: trace when none is declared.
                source_class=body.get("source_class")
                or ("imported" if body["source_trace"].startswith("okf:") else "asserted"),
                verification="none",
            )
            if body.get("proposed"):
                return {"status": "proposed"}  # the rule is not read, so it adds no advisory
            if self.reviewed:
                return {"status": "proposed", "advisories": [SET_ADVISORY]}
            return {"status": "active"}
        if op == "memory.link":
            edge = canonical_edge(body["from_key"], body["to_key"], body["relation"])
            row = (edge.from_key, edge.to_key, edge.relation, self.author)
            if body.get("tombstone"):
                # The caller's row alone: another author's row of the edge stays.
                self.link_rows.pop(row, None)
                others = sum(1 for held in self.link_rows if held[:3] == row[:3])
                return {"linked": False, "other_authors": others}
            self.link_rows[row] = body.get("explanation", "")
            return {"linked": True}
        if op == "memory.import_evidence":
            # A chunk or digest that holds a refused text is left out, counted and named,
            # and the rest of the call is written.
            chunks, digests = body.get("chunks") or [], body.get("digests") or []
            gone = [c for c in chunks if self._refuses(c["content"])]
            gone_digests = [d for d in digests if self._refuses(d["summary_text"])]
            if (gone or gone_digests) and not self.drops_refused_evidence:
                raise _forgotten(op)
            written = [(c["session_id"], c["chunk_index"]) for c in chunks if c not in gone]
            self.evidence_written += written
            return {
                "chunks_written": len(written),
                "digests_written": len(digests) - len(gone_digests),
                "skipped": len(gone) + len(gone_digests),
                "forgotten_chunks": [f"{c['session_id']}:{c['chunk_index']}" for c in gone],
                "forgotten_digests": [d["session_id"] for d in gone_digests],
            }
        if op == "memory.delete_version":
            if self.older_server and "withdraw_version" in body:
                raise _no_such_field(op, "withdraw_version")
            ident = (body["agent"], body["session_id"], body["memory_key"])
            row = self.rows.get(ident)
            if row is None:
                return {"tombstoned": False, "found": False}
            if str(row["version"]) != body["version"]:
                return {"tombstoned": False, "reason": "version_changed"}
            del self.rows[ident]
            # A delete refuses the text it removes; a withdrawal records no refusal.
            if isinstance(row.get("value"), str) and not body.get("withdraw_version"):
                self.refused.add(row["value"])
            return {"tombstoned": True}
        raise AssertionError(op)

    async def __aenter__(self) -> _FakeLoom:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    def _refuses(self, text: str) -> bool:
        """Whether `text` holds a text deleted here."""
        return any(deleted in text for deleted in self.refused)

    def writes(self) -> list[str]:
        return [
            op
            for op, _ in self.calls
            if op in ("memory.set", "memory.link", "memory.delete_version")
        ]


class _Deployment:
    """A fake Loom per namespace, and the namespace listings a caller of every namespace
    reads: the org's for an org admin, else its own, where list_mine also lists a
    namespace the token holds no role on (`unheld`): a member's claimed one (`jwt`), or
    for a token scoped per namespace or delegated, one its subject holds. `note` is a
    degraded note on the listing the caller reaches."""

    def __init__(
        self, *, caller: str = "admin", listing_refused: bool = False, note: str = ""
    ) -> None:
        self.by_namespace: dict[str, _FakeLoom] = {}
        self.caller = caller
        self.listing_refused = listing_refused
        self.notes = [note] if note else []

    def __getitem__(self, namespace: str) -> _FakeLoom:
        return self.by_namespace.setdefault(namespace, _FakeLoom())

    async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        rows = [{"namespace": ns, "kind": "memory"} for ns in sorted(self.by_namespace)]
        if op == "namespace.list":
            if self.listing_refused:
                raise cli_okf._OpRefused("namespace.list → HTTP 503", b'{"detail": {}}')
            code = {
                "member": "AUTH_INSUFFICIENT",
                "delegated": "AUTH_INSUFFICIENT",  # _check_creator refuses first
                "scoped": "IDENTITY_INCOMPLETE",
            }.get(self.caller)
            if code:
                refusal = json.dumps({"detail": {"code": code}}).encode()
                raise cli_okf._OpRefused(f"namespace.list → {code}", refusal)
            if any("restricted_unread" in n for n in self.notes):
                return {"rows": [], "degraded": self.notes}  # with the restricted set unread
            listed = [*rows, {"namespace": "code-x", "kind": "code"}]
            return {"rows": listed, "next_cursor": None, "degraded": self.notes}
        if op == "namespace.list_mine":
            # The token's role is answered on every row of these, else on a `jwt` row only.
            every_row = self.caller in ("scoped", "delegated")
            role = "writer" if every_row else None
            mine = [{**r, "role": "writer", "token_role": role} for r in rows]
            unheld = {"namespace": "unheld", "kind": "memory", "token_role": None}
            unheld["role"] = "writer" if every_row else "jwt"
            pending = {"namespace": "asked", "kind": "memory", "status": "pending"}
            return {
                "rows": [*mine, unheld, pending],
                "token_roles_read": True,
                "degraded": self.notes,
            }
        return await self[body["namespace"]].post(op, body)

    async def __aenter__(self) -> _Deployment:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass


def _prune_read(op: str, body: dict[str, Any]) -> bool:
    """Whether a call is prune's read of a candidate (the import's listing uses bulk_get too)."""
    return op == "memory.bulk_get" and body.get("fields") == cli_okf._PRUNE_FIELDS


def _listed(row: dict[str, Any]) -> dict[str, Any]:
    """The row as memory.list serves it: a high row without its hash and entities."""
    if row.get("sensitivity") != "high":
        return row
    return {**row, "content_sha256": "", "entities": []}


def _project(row: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """The row as a read with `fields` returns it: the key and the fields asked for."""
    if "fields" not in body:
        return row
    return {k: v for k, v in row.items() if k == "memory_key" or k in body["fields"]}


@pytest.fixture(autouse=True)
def _own_home(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A `--token` with no `--server-url` goes to the server a `loom login` session
    names: a home of the test's own holds none."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture
def loom(monkeypatch: pytest.MonkeyPatch) -> _FakeLoom:
    fake = _FakeLoom()
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: fake)
    return fake


def _export(
    out: Path,
    *flags: str,
    evidence: bool = False,
    links: bool = False,
    namespace: str | None = "dst",
    token: str = _TOKEN,
    org: str | None = "acme",
) -> dict[str, Any]:
    """Export namespace `dst` (every namespace with `namespace=None`) from the fake,
    without its typed links unless `links`, and return the root index's pointer."""
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["export", *(["--token", token] if token else [])]
        + (["--org", org] if org else [])
        + (["--namespace", namespace] if namespace else [])
        + ["--out", str(out), *([] if links else ["--no-links"]), *flags]
        + ([] if evidence else ["--no-evidence"])
    )
    assert int(args.func(args)) == 0
    return okf_lint.generation_pointer(okf_lint.read_bundle(out))


def _run(
    root: Path,
    *flags: str,
    agent: str | None = "okf-sync",
    namespace: str | None = "dst",
    org: str | None = "acme",
    token: str = _TOKEN,
) -> int:
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["import", str(root)]
        + (["--token", token] if token else [])
        + (["--namespace", namespace] if namespace is not None else [])
        + (["--org", org] if org is not None else [])
        + (["--agent", agent] if agent is not None else [])
        + list(flags)
    )
    return int(args.func(args))


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_import_routes_by_token_org_and_prints_only_the_namespace(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    root = _bundle(tmp_path, [_entry("a")])
    assert _run(root, *flags, org=None) == 0
    assert loom.calls and {body["org"] for _, body in loom.calls} == {"token-org"}
    output = capsys.readouterr()
    assert "namespace dst" in output.out
    assert "token-org" not in output.out + output.err


def test_a_second_import_of_the_same_bundle_writes_nothing(tmp_path: Path, loom: _FakeLoom):
    edge = {"from_key": "a", "to_key": "b", "relation": "supports", "author": "x"}
    root = _bundle(tmp_path, [_entry("a"), _entry("b")], edges=[edge])
    assert _run(root) == 0
    assert loom.writes() == ["memory.set", "memory.set", "memory.link"]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def _set_aside_copy_served_as_stored(root: Path, loom: _FakeLoom) -> None:
    """The copy of concept `a` after an import of `root` and a memory.set_aside, as a
    server serves it that sends a `source_trace` as it is stored: behind the prefix
    memory.set_aside stores, and written later than the text its file holds."""
    _bundle(root, [_entry("a", updated_at="2026-09-01T10:00:00")])
    assert _run(root) == 0
    copy = loom.rows[("okf-sync", "-", "a")]
    copy.update(
        source_trace=set_aside_trace(copy["source_trace"]), updated_at="2026-09-03T00:00:00"
    )
    loom.calls.clear()


def test_a_set_aside_copy_served_with_its_stored_trace_is_unchanged_while_it_holds_the_file(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when the import compares the served string with the trace it writes, and so
    sends a copy that holds the file's text once more."""
    _set_aside_copy_served_as_stored(tmp_path, loom)
    assert _run(tmp_path) == 0
    assert loom.writes() == []


def test_a_set_aside_copy_served_with_its_stored_trace_is_written_once_when_its_file_changed(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when the import reads such a copy as a row no import wrote, which it does
    not write over once the row is later than the file, or sends more than the one write
    of a changed copy."""
    _set_aside_copy_served_as_stored(tmp_path, loom)
    changed = _entry(
        "a", value="a fails when the part count passes 500.", updated_at="2026-09-02T09:00:00"
    )
    _bundle(tmp_path, [changed])
    assert _run(tmp_path) == 0
    assert loom.writes() == ["memory.set"]
    assert loom.rows[("okf-sync", "-", "a")]["value"] == "a fails when the part count passes 500."


def test_a_row_bulk_get_answers_with_another_is_written_again(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    # The listed row went away before the key read, and bulk_get answered with another row:
    # its fields are not the listed row's, so the concept is written, not skipped.
    root = _bundle(tmp_path, [_entry("a")])
    assert _run(root) == 0
    loom.answered_by_another = {"a"}
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == ["memory.set"]


def test_a_second_import_of_a_high_concept_writes_nothing(tmp_path: Path, loom: _FakeLoom):
    # memory.list hides a high row's hash and entities; the import reads them by key.
    secret = "the deploy key is test-secret-0000"
    root = _bundle(tmp_path, [_entry("a", value=secret)])
    assert _run(root) == 0
    assert loom.writes() == ["memory.set"]
    assert next(iter(loom.rows.values()))["sensitivity"] == "high"
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"value": "a fails when the part count passes 500."},
        {"tags": ["lesson", "flaky"]},
        {"confidence": 0.5},
        {"valid_at": "2026-08-31T08:00:00"},
        {"valid_to": "2026-12-01T00:00:00"},
        {"entities": ["MergeTree", "S3"]},
        {"source_class": "derived"},
        {"files": ["src/retry.py"]},
        {"pinned": True},
    ],
    ids=lambda c: next(iter(c), "nothing"),
)
def test_a_changed_value_or_field_is_written(
    tmp_path: Path, loom: _FakeLoom, change: dict[str, Any]
) -> None:
    assert _run(_bundle(tmp_path / "1", [_entry("a")])) == 0
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2", [_entry("a", **change)])) == 0
    sets = [b["memory_key"] for op, b in loom.calls if op == "memory.set"]
    assert sets == (["a"] if change else [])


def test_a_source_row_that_stops_declaring_derived_is_rewritten(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    # Copied as derived, then rewritten at the source with the same bytes and no class: the
    # copy must become imported, as the server stores an undeclared okf: row.
    assert _run(_bundle(tmp_path / "1", [_entry("a", source_class="derived")])) == 0
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2", [_entry("a")])) == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.set"] == ["a"]
    assert loom.rows[("okf-sync", "-", "a")]["source_class"] == "imported"


def test_a_changed_type_is_written(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root) == 0
    # Edited in place: an export would also move the file, which changes source_trace.
    concept = root / "semantic" / "a.md"
    concept.write_text(
        concept.read_text().replace("memory_type: semantic", "memory_type: episodic")
    )
    loom.calls.clear()
    assert _run(root) == 0
    assert [b["memory_type"] for op, b in loom.calls if op == "memory.set"] == ["episodic"]


def test_a_procedural_concept_the_target_retyped_is_unchanged(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when a procedural concept whose value is no procedure, which the target
    stores as semantic with the tag that says so, is sent again on the next run, or when
    a copy of any other type than that one is left as it is."""
    entries = [
        _entry("prose", memory_type="procedural"),
        _entry("steps", memory_type="procedural", value=_STEPS),
    ]
    root = _bundle(tmp_path / "b", entries)
    assert _run(root) == 0
    sent = {b["memory_key"]: b for op, b in loom.calls if op == "memory.set"}
    assert sent["prose"]["memory_type"] == "procedural" and RETYPE_TAG not in sent["prose"]["tags"]
    copy = loom.rows[("okf-sync", "-", "prose")]
    assert copy["memory_type"] == "semantic" and RETYPE_TAG in copy["tags"]
    assert loom.rows[("okf-sync", "-", "steps")]["memory_type"] == "procedural"
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    # A copy of another type than the one the target gives this write, the tags as sent.
    copy["memory_type"] = "episodic"
    copy["tags"] = [t for t in copy["tags"] if t != RETYPE_TAG]
    assert _run(root) == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.set"] == ["prose"]


def test_a_copy_into_the_same_namespace_name_is_left_alone(tmp_path: Path, loom: _FakeLoom):
    # The CronJob's setup: the same org and namespace on both sides, so no origin tags
    # and no declared source_class.
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root, namespace="src") == 0
    assert "source_class" not in next(b for op, b in loom.calls if op == "memory.set")
    loom.calls.clear()
    assert _run(root, namespace="src") == 0
    assert loom.writes() == []


def test_a_bundle_moved_to_another_directory_is_unchanged(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each run may export to a fresh directory; the trace names the path inside the bundle.
    edge = {"from_key": "a", "to_key": "c", "relation": "supports", "author": "x"}
    first = _bundle(tmp_path / "run-1", [_entry("a"), _entry("c")], edges=[edge])
    monkeypatch.chdir(first)
    assert _run(Path(".")) == 0
    traces = {b["source_trace"] for op, b in loom.calls if op == "memory.set"}
    assert traces == {"okf:semantic/a.md", "okf:semantic/c.md"}
    link = next(b for op, b in loom.calls if op == "memory.link")
    assert link["explanation"] == "okf bundle: semantic/a.md"
    loom.calls.clear()
    moved = _bundle(tmp_path / "elsewhere" / "tmp.x7f2", [_entry("a"), _entry("c")], edges=[edge])
    assert _run(moved) == 0
    assert loom.writes() == []


def test_only_the_new_key_is_written(tmp_path: Path, loom: _FakeLoom) -> None:
    root = tmp_path / "b"
    assert _run(_bundle(root, [_entry("a")])) == 0
    loom.calls.clear()
    assert _run(_bundle(root, [_entry("a"), _entry("c")])) == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.set"] == ["c"]


def test_live_rows_are_read_past_one_page(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_okf, "_PAGE", 2)
    monkeypatch.setattr(cli_okf, "_BULK", 2)
    root = _bundle(tmp_path / "b", [_entry(f"k{i}") for i in range(5)])

    def by_key() -> list[tuple[int, list[str]]]:
        reads = [b for op, b in loom.calls if op == "memory.bulk_get"]
        return [(len(b["memory_keys"]), b["fields"]) for b in reads]

    assert _run(root) == 0
    # No listing returned these keys yet: they are read by key in the same batches, for
    # what tells a rejected row and no more.
    assert by_key() == [(n, cli_okf._REJECTED_FIELDS) for n in (2, 2, 1)]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    offsets = [b["offset"] for op, b in loom.calls if op == "memory.list"]
    assert offsets == [0, 2, 4]
    assert by_key() == [(n, cli_okf._BULK_FIELDS) for n in (2, 2, 1)]


def test_an_import_without_an_agent_reads_in_full_only_the_rows_it_may_write(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root, agent=None) == 0
    for i in range(3):  # other writers' rows the listing returns
        loom.put("other", "x", session_id=f"s{i}")
    loom.calls.clear()
    assert _run(root, agent=None) == 0
    full = [b for op, b in loom.calls if op == "memory.bulk_get"]
    assert [b["memory_keys"] for b in full if b["fields"] == cli_okf._BULK_FIELDS] == [["a"]]


_TWO_WAIT = (
    "2 writes are stored as proposals and are served after an admin accepts them "
    "(loom proposals list --namespace dst --org acme):"
)


def test_a_pending_proposal_that_holds_the_concept_is_unchanged_and_named(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a concept the target holds as a pending proposal, one that names a source
    among them, is sent again (a new version and a reinforcement on every run), is not
    counted as unchanged, or is no longer named among the keys that wait for a review; or
    when a key still waits once its proposal is accepted."""
    loom.reviewed = True
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b", source_resource_id="doc://runbook")])
    assert _run(root) == 0
    assert "0 written, 2 stored as proposals, 0 unchanged" in capsys.readouterr().out
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    out = capsys.readouterr().out.splitlines()
    assert out[-4:-1] == [_TWO_WAIT, "  a", "  b"]
    assert out[-1].startswith("2 rows from the bundle into acme/dst: 0 written, 2 unchanged, ")
    for row in loom.rows.values():
        row["status"] = "active"  # an administrator accepted them
    assert _run(root) == 0
    assert loom.writes() == []
    assert "stored as" not in capsys.readouterr().out


def test_a_pending_proposal_whose_concept_changed_is_sent(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a pending proposal is left as it is although its concept changed in the
    bundle, or when the run then names only one of the two keys that wait."""
    loom.reviewed = True
    assert _run(_bundle(tmp_path / "1", [_entry("a"), _entry("b")])) == 0
    loom.calls.clear()
    capsys.readouterr()
    changed = _entry("b", value="b fails when the part count passes 500.")
    assert _run(_bundle(tmp_path / "2", [_entry("a"), changed])) == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.set"] == ["b"]
    out = capsys.readouterr().out.splitlines()
    assert out[-4:-1] == [_TWO_WAIT, "  a", "  b"]
    assert "0 written, 1 stored as a proposal, 1 unchanged, 0 failed" in out[-1]


def test_a_changed_concept_over_a_pending_proposal_stays_a_proposal_for_every_caller(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import by a caller the review rule does not cover (a person, or
    anyone once the rule is off) sends a changed concept over a pending proposal as a
    plain write, which the target refuses; when that run does not count it as stored as a
    proposal and name its key as waiting; or when a concept the target does not hold is
    sent as a proposal too."""
    loom.reviewed = True
    assert _run(_bundle(tmp_path / "1", [_entry("a"), _entry("b")])) == 0
    loom.reviewed = False  # a new fact of this caller is stored as served unless it asks
    loom.calls.clear()
    capsys.readouterr()
    text = "b fails when the part count passes 500."
    changed = [_entry("a"), _entry("b", value=text), _entry("c")]
    assert _run(_bundle(tmp_path / "2", changed)) == 0
    sent = [b for op, b in loom.calls if op == "memory.set"]
    assert [(b["memory_key"], b.get("proposed")) for b in sent] == [("b", True), ("c", None)]
    held = {key: (row["status"], row["value"]) for (_a, _s, key), row in loom.rows.items()}
    assert held["a"][0] == "proposed" and held["b"] == ("proposed", text)
    assert held["c"][0] == "active"
    out = capsys.readouterr().out.splitlines()
    assert out[-4:-1] == [_TWO_WAIT, "  a", "  b"]
    assert "1 written, 1 stored as a proposal, 1 unchanged, 0 failed" in out[-1]


def test_a_caller_the_review_rule_does_not_cover_leaves_a_pending_proposal(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import by a caller the review rule does not cover (a person, or
    anyone once the rule is off) sends a pending proposal that already holds the concept,
    a plain write the target refuses; or when that run no longer counts it as unchanged
    and names its key as waiting."""
    loom.reviewed = True
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")])
    assert _run(root) == 0
    loom.reviewed = False  # a new fact of this caller is stored as served
    loom.calls.clear()
    capsys.readouterr()
    assert _run(root) == 0
    assert loom.writes() == []
    assert {row["status"] for row in loom.rows.values()} == {"proposed"}
    out = capsys.readouterr().out.splitlines()
    assert out[-4:-1] == [_TWO_WAIT, "  a", "  b"]
    assert "0 written, 2 unchanged, 0 failed" in out[-1]


_ONE_WAITS = (
    "1 write is stored as a proposal and is served after an admin accepts it "
    "(loom proposals list --namespace dst --org acme):"
)
_REJECTED_B = "  skipped semantic/b.md: rejected at the target"
_B_CHANGED = "b fails when the part count passes 500."


def _sets(loom: _FakeLoom) -> list[tuple[str, Any]]:
    """Each memory.set sent: its key and whether it asked to be stored as a proposal."""
    return [(b["memory_key"], b.get("proposed")) for op, b in loom.calls if op == "memory.set"]


def test_a_rejected_proposal_that_holds_the_concept_is_skipped_named_and_counted(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run after a rejection sends the concept again (no listing returns a
    rejected row, so it reads as new and is back in the review queue with one more
    version), does not name its file, counts it as unchanged, written, stored as a
    proposal or failed, names its key as waiting, or exits other than 0; on the run after
    the rejection or on the one after that."""
    loom.reviewed = True
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")])
    assert _run(root) == 0
    loom.decide("b", "reject")
    held = dict(loom.rows[("okf-sync", "-", "b")])
    for _ in range(2):
        loom.calls.clear()
        capsys.readouterr()
        assert _run(root) == 0
        assert loom.writes() == []
        printed = capsys.readouterr()
        out = printed.out.splitlines()
        assert printed.err == "" and out[-4:-1] == [_REJECTED_B, _ONE_WAITS, "  a"]
        counts = "0 written, 1 unchanged, 0 failed, 1 rejected at the target ("
        assert f"2 rows from the bundle into acme/dst: {counts}" in out[-1]
        assert loom.rows[("okf-sync", "-", "b")] == held


@pytest.mark.parametrize("covered", [True, False], ids=["under_the_rule", "not_under_it"])
def test_a_rejected_proposal_whose_concept_changed_is_proposed_by_every_caller(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str], covered: bool
) -> None:
    """Fails when a concept that changed since its proposal was rejected is not sent (the
    reviewer judged other content); when a caller the review rule does not cover (a
    person, or anyone once the rule is off), whose plain write over a rejected proposal
    the target refuses, fails the run instead of sending the concept as a proposal; or
    when the run does not count it as stored as a proposal and name its key as waiting."""
    loom.reviewed = True
    assert _run(_bundle(tmp_path / "1", [_entry("a"), _entry("b")])) == 0
    loom.decide("b", "reject")
    loom.reviewed = covered
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2", [_entry("a"), _entry("b", value=_B_CHANGED)])) == 0
    # Under the rule the target stores the plain write as a proposal. It refuses any other
    # caller's, and the import then sends the concept as one.
    assert _sets(loom) == ([("b", None)] if covered else [("b", None), ("b", True)])
    row = loom.rows[("okf-sync", "-", "b")]
    assert (row["status"], row["value"]) == ("proposed", _B_CHANGED)
    printed = capsys.readouterr()
    out = printed.out.splitlines()
    assert printed.err == "" and out[-4:-1] == [_TWO_WAIT, "  a", "  b"]
    assert "0 written, 1 stored as a proposal, 1 unchanged, 0 failed (" in out[-1]
    assert "rejected at the target" not in printed.out


@pytest.mark.parametrize("covered", [False, True], ids=["not_under_the_rule", "under_it"])
def test_a_copy_marked_wrong_is_skipped_until_its_concept_changes(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str], covered: bool
) -> None:
    """Fails when a copy marked wrong at the target (`memory.reject`) returns as active on
    a run of the unchanged bundle, is not named and counted apart, or fails the run; or
    when the concept, once it changed, is not sent over the copy as a plain write, which
    the target stores as it stores a new concept: served, or, for a caller the review
    rule covers, as a proposal that the run counts and names as waiting."""
    assert _run(_bundle(tmp_path / "1", [_entry("a"), _entry("b")])) == 0
    loom.mark_wrong("okf-sync", "b")
    loom.reviewed = covered  # the rule is turned on after the copies were served
    held = dict(loom.rows[("okf-sync", "-", "b")])
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2", [_entry("a"), _entry("b")])) == 0
    assert loom.writes() == [] and loom.rows[("okf-sync", "-", "b")] == held
    printed = capsys.readouterr()
    assert printed.err == "" and _REJECTED_B in printed.out.splitlines()
    assert "0 written, 1 unchanged, 0 failed, 1 rejected at the target (" in printed.out
    assert "stored as" not in printed.out
    assert _run(_bundle(tmp_path / "3", [_entry("a"), _entry("b", value=_B_CHANGED)])) == 0
    assert _sets(loom) == [("b", None)]
    row = loom.rows[("okf-sync", "-", "b")]
    assert (row["status"], row["value"]) == ("proposed" if covered else "active", _B_CHANGED)
    out = capsys.readouterr().out
    assert "rejected at the target" not in out
    if covered:
        assert out.splitlines()[-3:-1] == [_ONE_WAITS, "  b"]
        assert "0 written, 1 stored as a proposal, 1 unchanged, 0 failed (" in out
    else:
        assert "1 written, 1 unchanged, 0 failed (" in out and "stored as" not in out


def test_a_refused_write_over_a_rejected_row_is_sent_once_as_a_proposal_and_no_other(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a caller the target refuses every write of (403) has a new concept sent
    a second time as a proposal, has the changed concept over a rejected row sent more
    than once as one, or does not get each concept counted as failed once with exit 1."""
    assert _run(_bundle(tmp_path / "1", [_entry("b")])) == 0
    loom.mark_wrong("okf-sync", "b")
    loom.calls.clear()
    capsys.readouterr()

    serve = loom.post

    async def forbidden(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op != "memory.set":
            return await serve(op, body)
        loom.calls.append((op, body))
        raise _refusal(op, 403, AuthInsufficientError("no writer role in the namespace"))

    monkeypatch.setattr(loom, "post", forbidden)
    assert _run(_bundle(tmp_path / "2", [_entry("a"), _entry("b", value=_B_CHANGED)])) == 1
    assert _sets(loom) == [("a", None), ("b", None), ("b", True)]
    printed = capsys.readouterr()
    assert printed.err.count("✗") == 2
    assert "0 written, 0 unchanged, 2 failed (" in printed.out


def test_a_reopened_proposal_is_counted_as_a_pending_one(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a proposal a reviewer rejected and then reopened is sent again, is still
    named or counted as rejected at the target, or is not counted as unchanged and named
    among the keys that wait for a review."""
    loom.reviewed = True
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")])
    assert _run(root) == 0
    loom.decide("b", "reject")
    assert _run(root) == 0
    assert _REJECTED_B in capsys.readouterr().out.splitlines()
    loom.decide("b", "reopen")
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    printed = capsys.readouterr().out
    out = printed.splitlines()
    assert out[-4:-1] == [_TWO_WAIT, "  a", "  b"]
    assert "0 written, 2 unchanged, 0 failed (" in out[-1]
    assert "rejected at the target" not in printed


def test_a_dry_run_names_a_rejected_copy_and_leaves_it_out_of_the_rows_it_would_write(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run lists a concept whose copy was rejected at the target among
    the rows it would write, does not print its line, or leaves it out of the counts."""
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")])
    assert _run(root) == 0
    loom.mark_wrong("okf-sync", "b")
    loom.calls.clear()
    capsys.readouterr()
    assert _run(root, "--dry-run") == 0
    printed = capsys.readouterr()
    assert loom.writes() == [] and printed.err == ""
    assert _REJECTED_B in printed.out.splitlines() and "semantic/b.md →" not in printed.out
    assert "dry run: 0 of 2 rows (1 unchanged, 1 rejected at the target)" in printed.out


_VERIFIED = {"verification": "human", "verified_by": "human:alice@example.com"}
_PIN_AND_FILES = {"pinned": True, "files": ["src/retry.py"]}
_SOURCE = {"source_resource_id": "doc://runbook"}


@pytest.mark.parametrize(
    ("held", "then", "sent_once_back"),
    [
        ({}, {"tags": ["lesson", "storage"]}, True),
        ({}, {"status": "conflicted"}, True),  # the bundle gains `okf:status:draft`
        ({}, {"confidence": 0.5}, True),
        ({}, _VERIFIED, True),  # the bundle gains `okf:verified_by:`
        ({}, _PIN_AND_FILES, True),
        ({}, _SOURCE, True),
        (_SOURCE, {"source_resource_id": "doc://handbook"}, True),
        (_SOURCE, {"source_resource_id": ""}, True),  # the bundle has no `sources:` for it
        (_SOURCE, {}, False),
        (_PIN_AND_FILES, {}, False),
    ],
    ids=["a_tag", "okf_status", "confidence", "verified_by", "gains_pin_and_files"]
    + ["gains_a_source", "another_source", "drops_its_source", "holds_the_source"]
    + ["holds_pin_and_files"],
)
def test_a_rejected_copy_is_compared_by_its_text_alone(
    tmp_path: Path,
    loom: _FakeLoom,
    capsys: pytest.CaptureFixture[str],
    held: dict[str, Any],
    then: dict[str, Any],
    sent_once_back: bool,
) -> None:
    """Fails when a concept whose copy the target marked wrong is sent again although its
    text is the one rejected, because something else of it differs from the copy: a tag, a
    supersession or conflict flag at the source (`okf:status:`), its confidence, a
    verification, a pin, files, or a source resource. Each would return the copy as active
    on the next run. Or when the read by key of the copy asks for more than tells a
    rejected row, the changed metadata does not reach the target once the copy is brought
    back, or a copy brought back that holds the concept, its source included, is sent."""
    assert _run(_bundle(tmp_path / "1", [_entry("a"), _entry("b", **held)])) == 0
    loom.mark_wrong("okf-sync", "b")
    copy = dict(loom.rows[("okf-sync", "-", "b")])
    root = _bundle(tmp_path / "2", [_entry("a"), _entry("b", **{**held, **then})])
    for _ in range(2):
        loom.calls.clear()
        capsys.readouterr()
        assert _run(root) == 0
        assert loom.writes() == [] and loom.rows[("okf-sync", "-", "b")] == copy
        printed = capsys.readouterr().out
        assert _REJECTED_B in printed.splitlines()
        assert "0 written, 1 unchanged, 0 failed, 1 rejected at the target (" in printed
        asked = [b["fields"] for op, b in loom.calls if op == "memory.bulk_get"]
        # Two reads by key, the cost docs/operations/okf-sync.md states: a's and b's.
        assert cli_okf._REJECTED_FIELDS in asked and len(asked) == 2
    # A reopen makes the copy a pending proposal, which is compared as a live row is: the
    # next run sends the concept to it, and the one after that finds nothing to send.
    loom.decide("b", "reopen")
    loom.calls.clear()
    assert _run(root) == 0
    assert _sets(loom) == ([("b", True)] if sent_once_back else [])
    loom.calls.clear()
    assert _run(root) == 0
    assert _sets(loom) == []


def test_a_first_import_of_a_bundle_with_files_and_a_source_asks_no_target_for_them(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when the read by key of concepts no listing returned asks for `files`, for
    `source_resource_id`, or for any field beyond the four docs/operations/okf-sync.md
    names: a target that does not serve a field answers 422 for it, so the first import
    would exit 1 there before any write."""
    carried = _entry("a", files=["src/retry.py"], source_resource_id="doc://runbook")
    root = _bundle(tmp_path / "b", [carried, _entry("b")])
    assert _run(root) == 0
    asked = [b["fields"] for op, b in loom.calls if op == "memory.bulk_get"]
    assert asked == [["status", "content_sha256", "source_trace", "updated_at"]]
    written = loom.rows[("okf-sync", "-", "a")]
    assert (written["files"], written["source_resource_id"]) == (["src/retry.py"], "doc://runbook")


def test_a_rejected_row_that_answers_for_another_key_is_not_the_concepts_copy(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a rejected row memory.bulk_get answers a key with in place of the row
    asked for (`resolved_from`: a chunk id's parent fact) is read as the concept's
    rejected copy, so the concept is skipped where the target holds no row of its key."""
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root) == 0
    loom.mark_wrong("okf-sync", "a")
    loom.answered_by_another = {"a"}
    loom.calls.clear()
    capsys.readouterr()
    assert _run(root) == 0
    assert _sets(loom) == [("a", None)]
    assert "rejected at the target" not in capsys.readouterr().out


def test_a_row_rejected_since_the_export_is_not_read_as_changed_in_loom(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row no import wrote that was marked wrong after the export counts as
    changed in Loom since the export, which exits 1 and writes nothing: the row whose
    file was edited is written, and the one whose file holds the same text is named as
    rejected and not sent, also where the file cannot carry the stored value exactly and
    only the hash the export recorded says so."""
    for key in ("a", "b"):  # rows written in this Loom, not by an import
        loom.put("claude", key, value=f"{key} holds", memory_type="semantic", confidence=1.0)
        loom.rows[("claude", "-", key)].update(
            source_trace="mcp:loom_memory_set",
            tags=["lesson"],
            content_sha256=sha256_value(f"{key} holds"),
            updated_at="2026-09-01T00:00:00",
        )
    # b's stored value ends in a newline, which its file cannot carry
    loom.rows[("claude", "-", "b")].update(
        value="b holds\n", content_sha256=sha256_value("b holds\n")
    )
    repo = tmp_path / "repo"
    _export(repo)
    for key in ("a", "b"):
        loom.mark_wrong("claude", key)
        loom.rows[("claude", "-", key)]["updated_at"] = "2026-09-02"  # the mark is a write
    edited = repo / "semantic" / "a.md"
    edited.write_text(edited.read_text().replace("a holds", "a holds twice"))
    loom.calls.clear()
    capsys.readouterr()
    assert _run(repo, agent=None) == 0
    assert _sets(loom) == [("a", None)]
    held = {key: (row["status"], row["value"]) for (_a, _s, key), row in loom.rows.items()}
    assert held == {"a": ("active", "a holds twice"), "b": ("rejected", "b holds\n")}
    printed = capsys.readouterr()
    assert "changed in Loom since the export" not in printed.err  # the lint names the edit
    assert _REJECTED_B in printed.out.splitlines()
    assert "1 written, 0 unchanged, 0 failed, 1 rejected at the target (" in printed.out


def test_a_row_edited_in_loom_and_then_rejected_is_not_written_over(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row no import wrote that was revised in Loom after the export and
    then marked wrong is written over with its older file, which returns it as active
    with content Loom replaced and exits 0, where a live row in that state is refused;
    with the file unedited (b) or edited since (a). Or when such a row is counted as
    rejected at the target, or a dry run plans its write."""
    for key in ("a", "b"):  # rows written in this Loom, not by an import
        loom.put("claude", key, value=f"{key} holds", memory_type="semantic", confidence=1.0)
        loom.rows[("claude", "-", key)].update(
            source_trace="mcp:loom_memory_set",
            tags=["lesson"],
            content_sha256=sha256_value(f"{key} holds"),
            updated_at="2026-09-01T00:00:00",
        )
    repo = tmp_path / "repo"
    _export(repo)
    for key in ("a", "b"):
        revised = f"{key} holds more"
        loom.rows[("claude", "-", key)].update(
            value=revised, content_sha256=sha256_value(revised), updated_at="2026-09-02"
        )
        loom.mark_wrong("claude", key)
        loom.rows[("claude", "-", key)]["updated_at"] = "2026-09-03"  # the mark is a write
    edited = repo / "semantic" / "a.md"
    edited.write_text(edited.read_text().replace("a holds", "a holds twice"))
    held = {ident: dict(row) for ident, row in loom.rows.items()}
    loom.calls.clear()
    capsys.readouterr()
    assert _run(repo, "--dry-run", agent=None) == 1
    counted = "(0 unchanged, 2 changed in Loom since the export)"
    assert f"dry run: 0 of 2 rows {counted}" in capsys.readouterr().out
    assert _run(repo, agent=None) == 1
    assert loom.writes() == [] and loom.rows == held
    printed = capsys.readouterr()
    for path in ("semantic/a.md", "semantic/b.md"):
        assert f"{path}: changed in Loom since the export, not written" in printed.err
    assert "0 written, 0 unchanged, 0 failed, 2 changed in Loom since the export (" in printed.out
    assert "rejected at the target" not in printed.out


def test_a_row_edited_and_then_rejected_fails_no_run_once_its_file_left_or_the_row_is_back(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the line of a row edited in Loom and then rejected tells its reader only
    to export again, which rewrites no file of a rejected row and so ends no failing run; or
    when what the line gives instead stops holding: the run fails no more once the file
    is removed (a), or once the row is served again and an export rewrote its file (b,
    whose status is set to active here, as an accepted reopen or a withdrawn decision mark
    leaves it)."""
    for key in ("a", "b", "c"):  # rows written in this Loom, not by an import
        loom.put("claude", key, value=f"{key} holds", memory_type="semantic", confidence=1.0)
        loom.rows[("claude", "-", key)].update(
            source_trace="mcp:loom_memory_set",
            tags=["lesson"],
            content_sha256=sha256_value(f"{key} holds"),
            updated_at="2026-09-01T00:00:00",
        )
    repo = tmp_path / "repo"
    _export(repo)
    for key in ("a", "b"):
        revised = f"{key} holds more"
        loom.rows[("claude", "-", key)].update(
            value=revised, content_sha256=sha256_value(revised), updated_at="2026-09-02"
        )
        loom.mark_wrong("claude", key)
        loom.rows[("claude", "-", key)]["updated_at"] = "2026-09-03"  # the mark is a write
    a, b = repo / "semantic" / "a.md", repo / "semantic" / "b.md"
    capsys.readouterr()
    assert _run(repo, agent=None) == 1
    err = capsys.readouterr().err
    remedy = (
        "the row is rejected there and no export writes it: remove this file, or have the row "
        "served again (reopen and accept it, or, for a decision, withdraw its mark) and then "
        "export again and re-apply any edit of this file"
    )
    for path in ("semantic/a.md", "semantic/b.md"):
        assert f"{path}: changed in Loom since the export, not written: {remedy}\n" in err
    loom.rows[("claude", "-", "b")].update(status="active", updated_at="2026-09-04")
    _export(repo)
    assert "b holds more" in b.read_text()
    a.unlink(missing_ok=True)  # whether or not the export left it
    capsys.readouterr()
    assert _run(repo, agent=None) == 0
    assert loom.writes() == []
    assert "0 written, 2 unchanged, 0 failed (" in capsys.readouterr().out


def test_a_pending_proposal_changed_since_the_export_is_told_to_wait_for_its_review(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the line of a row no import wrote that is a pending proposal newer than
    its file (rejected and reopened since the export, not yet accepted) tells its reader
    only to export again, which writes no file of a pending proposal and so ends no
    failing run; or when what the line gives instead stops holding: once a review accepted
    the row and an export rewrote its file, the edit applied again is written."""
    for key in ("a", "b"):  # rows written in this Loom, not by an import
        loom.put("claude", key, value=f"{key} holds", memory_type="semantic", confidence=1.0)
        loom.rows[("claude", "-", key)].update(
            source_trace="mcp:loom_memory_set",
            tags=["lesson"],
            content_sha256=sha256_value(f"{key} holds"),
            updated_at="2026-09-01T00:00:00",
        )
    repo = tmp_path / "repo"
    _export(repo)
    row = loom.rows[("claude", "-", "b")]
    row.update(status="proposed", requires_review=True, updated_at="2026-09-02")  # the reopen
    edited = repo / "semantic" / "b.md"
    edited.write_text(edited.read_text().replace("b holds", "b holds twice"))
    capsys.readouterr()
    assert _run(repo, agent=None) == 1
    assert loom.writes() == []
    line = (
        "semantic/b.md: changed in Loom since the export, not written: the row waits for a "
        "review there and no export writes it: remove this file, or have a review accept it "
        "and then export again and re-apply any edit of this file"
    )
    assert line in capsys.readouterr().err
    row.update(status="active", requires_review=False)  # a review accepts it
    _export(repo)
    edited.write_text(edited.read_text().replace("b holds", "b holds twice"))
    loom.calls.clear()
    assert _run(repo, agent=None) == 0
    assert _sets(loom) == [("b", None)]
    assert loom.rows[("claude", "-", "b")]["value"] == "b holds twice"


@pytest.mark.parametrize(
    ("trace", "exported_at", "sent"),
    [
        # The source changed the concept after the rejection: the rejection judged
        # other content, whoever wrote the row.
        ("mcp:loom_memory_set", "2026-09-03T00:00:00", True),
        # The row was not written by an import and is newer than the concept: the target
        # changed it, as a live row newer than its file was.
        ("mcp:loom_memory_set", "2026-09-01T00:00:00", False),
        # An import's copy holds what its source held: other content there is the
        # source's change, however old the export says it is.
        ("okf:semantic/a.md", "2026-09-01T00:00:00", True),
    ],
    ids=["updated_after_the_rejection", "older_than_the_rejection", "an_imports_copy"],
)
def test_a_rejected_row_with_other_content_is_written_unless_the_target_changed_it(
    tmp_path: Path,
    loom: _FakeLoom,
    capsys: pytest.CaptureFixture[str],
    trace: str,
    exported_at: str,
    sent: bool,
) -> None:
    """Fails when a concept whose content differs from its rejected row is not sent
    although the difference is the source's (an import's copy, or a concept updated
    after the rejection), which would fail every run whatever the source does; or when
    it is sent over a row no import wrote that is newer than the concept."""
    loom.put("claude", "a", value="a held", memory_type="semantic", confidence=1.0)
    loom.rows[("claude", "-", "a")].update(
        source_trace=trace, tags=["lesson"], content_sha256=sha256_value("a held")
    )
    loom.mark_wrong("claude", "a")
    loom.rows[("claude", "-", "a")]["updated_at"] = "2026-09-02T00:00:00"
    changed = "a holds since the fix"
    concept = _entry(
        "a",
        agent="claude",
        value=changed,
        content_sha256=sha256_value(changed),
        updated_at=exported_at,
    )
    assert _run(_bundle(tmp_path / "b", [concept]), agent=None) == (0 if sent else 1)
    row = loom.rows[("claude", "-", "a")]
    printed = capsys.readouterr()
    if sent:
        assert _sets(loom) == [("a", None)]
        assert (row["status"], row["value"]) == ("active", changed)
        assert "1 written, 0 unchanged, 0 failed (" in printed.out
    else:
        assert loom.writes() == [] and (row["status"], row["value"]) == ("rejected", "a held")
        assert "semantic/a.md: changed in Loom since the export" in printed.err
        assert (
            "0 written, 0 unchanged, 0 failed, 1 changed in Loom since the export (" in printed.out
        )


def test_prune_deletes_only_rows_the_import_wrote(tmp_path: Path, loom: _FakeLoom) -> None:
    # Each run exports to a fresh directory of the same name, as the CronJob does.
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    # Same agent, not stamped by an import: someone else's row under that agent.
    loom.put("okf-sync", "hand-written", source_trace="cli:manual", tags=[])
    # Another writer's row with an import-looking trace.
    loom.put("bot", "bot-note", source_trace="okf:b/x.md", tags=[])
    loom.calls.clear()

    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0

    deleted = [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"]
    assert deleted == ["gone"]
    assert ("okf-sync", "-", "hand-written") in loom.rows
    assert ("bot", "-", "bot-note") in loom.rows


def test_prune_withdraws_a_set_aside_copy_whose_trace_is_served_as_stored(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """A server that serves a `source_trace` as it is stored sends a set-aside row's
    behind memory.set_aside's prefix. Fails when the prune tells a copy by the start of
    that string, and so keeps a set-aside copy whose file left the bundle, or when it
    withdraws a set-aside row no import wrote."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    copy = loom.rows[("okf-sync", "-", "gone")]
    copy["source_trace"] = set_aside_trace(copy["source_trace"])
    # Same agent and token, set aside, not stamped by an import.
    hand = set_aside_trace("cli:manual")
    loom.put("okf-sync", "hand-written", source_trace=hand, tags=[], actor=_ACTOR)
    loom.calls.clear()

    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0

    deleted = [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"]
    assert deleted == ["gone"]
    assert ("okf-sync", "-", "hand-written") in loom.rows


def test_prune_withdraws_the_copy_under_its_exact_identity_and_version(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when the prune's memory.delete_version goes without `withdraw_version`, with
    which the target removes the copy and records no refusal of its text, or names another
    identity, key or version than the copy the listing saw."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    version = loom.rows[("okf-sync", "-", "gone")]["version"]
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert [body for op, body in loom.calls if op == "memory.delete_version"] == [
        {
            "org": "acme",
            "namespace": "dst",
            "agent": "okf-sync",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "gone",
            "version": str(version),
            "withdraw_version": True,
        }
    ]
    assert loom.refused == set()


def test_prune_dry_run_lists_and_writes_nothing(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    loom.calls.clear()
    root = _bundle(tmp_path / "2" / "b", [_entry("a", tags=["changed"])])
    assert _run(root, "--prune", "--dry-run") == 0
    assert loom.writes() == []
    out = capsys.readouterr().out
    assert "would delete gone" in out
    assert "dry run: 1 of 1 rows" in out
    assert "1 would be pruned" in out


def test_prune_withdraws_a_pending_proposal_whose_key_left_the_bundle(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a pending proposal an earlier import wrote stays in the review queue
    after its key left the bundle, or is not counted as pruned."""
    loom.reviewed = True
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    assert loom.rows[("okf-sync", "-", "gone")]["status"] == "proposed"
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"] == ["gone"]
    assert loom.writes() == ["memory.delete_version"]
    assert sorted(k for _a, _s, k in loom.rows) == ["a"]
    last = capsys.readouterr().out.splitlines()[-1]
    assert "0 written, 1 unchanged, 0 failed" in last and ", 1 pruned" in last


def test_a_dry_run_plans_with_the_pending_proposals(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run lists a pending proposal that already holds its concept among
    the rows it would write, leaves a changed one out of them or out of the keys that
    wait, or leaves one whose key left the bundle out of the rows it would delete."""
    loom.reviewed = True
    entries = [_entry("a"), _entry("b"), _entry("gone")]
    assert _run(_bundle(tmp_path / "1" / "b", entries)) == 0
    loom.calls.clear()
    capsys.readouterr()
    root = _bundle(tmp_path / "2" / "b", [_entry("a"), _entry("b", tags=["changed"])])
    assert _run(root, "--prune", "--dry-run") == 0
    assert loom.writes() == []
    out = capsys.readouterr().out
    assert "  semantic/b.md → semantic:b " in out and "semantic/a.md" not in out
    assert "would delete gone" in out
    assert f"{_TWO_WAIT}\n  a\n  b\n" in out
    assert "dry run: 1 of 2 rows (1 unchanged)" in out
    assert "1 would be pruned" in out


def test_prune_refuses_an_empty_bundle(tmp_path: Path, loom: _FakeLoom) -> None:
    assert _run(tmp_path, "--prune", "--no-lint") == 2
    assert loom.calls == []


def test_prune_refuses_a_partial_or_edited_bundle(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")])
    (root / "semantic" / "b.md").unlink()  # the export stopped before this file
    assert _run(root, "--prune", "--no-lint") == 2
    assert loom.calls == []


def test_prune_refuses_a_bundle_without_a_corpus_digest(tmp_path: Path, loom: _FakeLoom):
    root = _bundle(tmp_path / "b", [_entry("a")])
    index = root / "index.md"
    index.write_text(index.read_text().replace("corpus_digest:", "digest_was:"))
    assert _run(root, "--prune", "--no-lint") == 2
    assert loom.calls == []


def test_timestamps_compare_as_utc_whole_seconds() -> None:
    assert cli_okf._when("2026-08-30T08:00:00.123456Z") == datetime(2026, 8, 30, 8)
    assert cli_okf._when("2026-08-30T10:00:00+02:00") == datetime(2026, 8, 30, 8)
    assert cli_okf._when("next tuesday") != cli_okf._when(None)


def test_a_key_held_by_two_writers_is_written_once_and_then_left(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    older = _entry("k", agent="a", value="old wording", updated_at="2026-08-01T00:00:00")
    newer = _entry("k", agent="b", value="new wording", updated_at="2026-08-02T00:00:00")
    root = _bundle(tmp_path / "b", [newer, older])
    assert _run(root) == 0
    sets = [b for op, b in loom.calls if op == "memory.set"]
    assert [b["value"] for b in sets] == ["new wording"]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_entities_the_target_extracted_are_not_a_change(tmp_path: Path, loom: _FakeLoom):
    root = _bundle(tmp_path / "b", [_entry("a", entities=[])])
    assert _run(root) == 0
    loom.rows[("okf-sync", "-", "a")]["entities"] = ["mergetree"]  # the target's extractor
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_a_bundle_not_marked_complete_is_written_and_not_pruned(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    # A --limit export, one taken while the source changed, or one an older release wrote:
    # its digest matches, yet it may hold only part of the namespace.
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    capsys.readouterr()
    loom.calls.clear()
    root = _bundle(
        tmp_path / "2" / "b", [_entry("a", value="changed"), _entry("new")], complete=False
    )
    assert _run(root, "--prune", "--no-lint") == 0
    assert loom.writes() == ["memory.set", "memory.set"]
    assert ("okf-sync", "-", "gone") in loom.rows
    out = capsys.readouterr()
    assert "not pruning this run" in out.err and "prune skipped" in out.out


def test_prune_never_reaches_another_writers_row_through_the_delete_fallback(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    loom.put("bot", "gone", source_trace="cli:bot", tags=[])
    listed = loom.post

    async def tombstoned_after_the_read(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await listed(op, body)
        if op == "memory.list":
            loom.rows.pop(("okf-sync", "-", "gone"), None)  # someone deletes our copy
        return out

    monkeypatch.setattr(loom, "post", tombstoned_after_the_read)
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert "memory.delete_version" not in loom.writes()
    assert ("bot", "-", "gone") in loom.rows
    # not ours any more, so not "kept"
    assert "0 pruned, 0 typed edges retracted\n" in capsys.readouterr().out


def test_verify_re_attests_the_row_in_its_own_session(tmp_path: Path, loom: _FakeLoom) -> None:
    entry = _entry(
        "a", session_id="s1", verification="human", verified_by="human:alice@example.com"
    )
    assert _run(_bundle(tmp_path / "b", [entry]), "--keep-sessions", "--verify") == 0
    verify = [b for op, b in loom.calls if op == "memory.verify"]
    assert [b["session_id"] for b in verify] == ["s1"]


def test_verify_re_attests_a_skipped_row_only_when_it_is_unattested(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    entry = _entry("a", verification="human", verified_by="human:alice@example.com")
    root = _bundle(tmp_path / "b", [entry])
    assert _run(root, "--verify") == 0
    loom.rows[("okf-sync", "-", "a")]["verification"] = "process"
    loom.calls.clear()
    assert _run(root, "--verify") == 0
    assert [op for op, _ in loom.calls if op in ("memory.set", "memory.verify")] == []

    for lost in ("stale", "none"):
        loom.rows[("okf-sync", "-", "a")]["verification"] = lost
        loom.calls.clear()
        assert _run(root, "--verify") == 0
        verify = [b for op, b in loom.calls if op == "memory.verify"]
        assert [(b["session_id"], b["memory_key"]) for b in verify] == [("-", "a")]
        assert "memory.set" not in loom.writes()


def test_an_edge_stored_under_its_canonical_verb_is_not_linked_again(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    # memory.link stores `a blocked_by c` as `c blocks a`.
    edge = {"from_key": "a", "to_key": "c", "relation": "blocked_by", "author": "x"}
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("c")], edges=[edge])
    assert _run(root) == 0
    assert loom.edges == [{"from_key": "c", "to_key": "a", "relation": "blocks"}]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_a_self_link_in_the_bundle_is_counted_and_never_sent(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    # A link stored before memory.link refused them, exported between the concepts of a key
    # two writers hold: sending it would fail every scheduled run with SELF_LINK.
    edges = [
        {"from_key": "a", "to_key": "a", "relation": "supports", "author": "x"},
        {"from_key": "a", "to_key": "c", "relation": "supports", "author": "x"},
    ]
    entries = [_entry("a"), _entry("a", agent="writer-b"), _entry("c")]
    assert _run(_bundle(tmp_path / "b", entries, edges=edges)) == 0
    assert loom.edges == [{"from_key": "a", "to_key": "c", "relation": "supports"}]
    assert "1 self links skipped" in capsys.readouterr().out


def test_an_edge_on_every_writer_of_a_key_is_linked_once(tmp_path: Path, loom: _FakeLoom):
    edge = {"from_key": "k", "to_key": "c", "relation": "supports", "author": "x"}
    entries = [
        _entry("k", agent="a", updated_at="2026-08-01T00:00:00"),
        _entry("k", agent="b", updated_at="2026-08-02T00:00:00"),
        _entry("c"),
    ]
    assert _run(_bundle(tmp_path / "b", entries, edges=[edge])) == 0
    assert [op for op in loom.writes() if op == "memory.link"] == ["memory.link"]


def test_prune_with_keep_sessions_deletes_only_the_session_that_lost_the_key(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    both = [_entry("k", session_id="s1"), _entry("k", session_id="s2", agent="writer-b")]
    assert _run(_bundle(tmp_path / "1" / "b", both), "--keep-sessions") == 0
    assert {(s, k) for (_a, s, k) in loom.rows} == {("s1", "k"), ("s2", "k")}
    loom.calls.clear()
    root = _bundle(tmp_path / "2" / "b", [_entry("k", session_id="s1")])
    assert _run(root, "--keep-sessions", "--prune") == 0
    deleted = [
        (b["session_id"], b["memory_key"]) for op, b in loom.calls if op == "memory.delete_version"
    ]
    assert deleted == [("s2", "k")]
    assert ("okf-sync", "s1", "k") in loom.rows


def test_a_tag_the_target_adds_is_not_a_change(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a", value="mail ops@example.com on a failure")])
    assert _run(root) == 0
    assert "sensitivity:medium" in loom.rows[("okf-sync", "-", "a")]["tags"]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


# The state of a record and a set-aside, as the server tags the row that holds them.
_OWNED = ["kind-status:supported", "kind-status-by:writer", "kind-status-on:2026-08-30"]
_SET_ASIDE = ["set-aside:scope", "set-aside-on:2026-08-31"]


def test_tags_the_server_owns_are_not_a_change(tmp_path: Path, loom: _FakeLoom) -> None:
    """Fails when a concept whose source row carries tags the server owns, which the
    target drops from the write, is sent again on the next run."""
    root = _bundle(tmp_path / "b", [_entry("a", tags=["lesson", *_OWNED, *_SET_ASIDE])])
    assert _run(root) == 0
    sent = next(b for op, b in loom.calls if op == "memory.set")
    assert {*_OWNED, *_SET_ASIDE} <= set(sent["tags"])
    kept = loom.rows[("okf-sync", "-", "a")]["tags"]
    assert "lesson" in kept and not {*_OWNED, *_SET_ASIDE} & set(kept)
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_a_tag_the_target_stamped_on_the_copy_is_not_a_change(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when a tag the target's server stamped on the copy (a set-aside made there)
    makes the next run write the row again, or when a tag someone else added there no
    longer does."""
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root) == 0
    copy = loom.rows[("okf-sync", "-", "a")]
    copy["tags"] = [*copy["tags"], *_SET_ASIDE]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    copy["tags"] = [*copy["tags"], "reviewed-here"]
    assert _run(root) == 0
    assert loom.writes() == ["memory.set"]
    assert set(_SET_ASIDE) <= set(copy_tags := loom.rows[("okf-sync", "-", "a")]["tags"])
    assert "reviewed-here" not in copy_tags


def test_prune_keeps_a_row_another_token_wrote_under_the_same_agent(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a")])) == 0
    # Someone else ran an import with `--agent okf-sync`: same agent and trace, other actor.
    loom.put("okf-sync", "theirs", source_trace="okf:other/x.md", tags=[], actor="human:bob")
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert "memory.delete_version" not in loom.writes()
    assert ("okf-sync", "-", "theirs") in loom.rows


def test_without_a_token_a_server_without_sign_in_takes_an_export_and_a_pruning_import(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run with no token (Loom Lite, whose server has no sign-in) is
    refused, sends an org other than the blank one the server fills, or prunes none of
    the rows it wrote, which such a server stamps with no actor."""
    empty_home(monkeypatch, tmp_path)
    loom.actor = ""
    assert (
        _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")]), org=None, token="") == 0
    )
    assert {body["org"] for _, body in loom.calls} == {""}
    loom.calls.clear()
    _export(tmp_path / "out", token="", org=None)
    assert loom.calls and {body["org"] for _, body in loom.calls} == {""}
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune", org=None, token="") == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"] == ["gone"]


def test_without_a_token_a_concept_from_a_named_org_coming_home_carries_no_origin(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run with no token, whose org the server fills, reads its blank org as
    an org named '' and tags a concept from its own namespace as a copy from elsewhere."""
    empty_home(monkeypatch, tmp_path)
    root = _bundle(tmp_path / "b", [_entry("a", org="acme")])
    assert _run(root, namespace="src", org=None, token="") == 0
    tags = loom.rows[("okf-sync", "-", "a")]["tags"]
    assert not [t for t in tags if t.startswith(okf.ORIGIN_TAG_PREFIX)], tags


def test_without_a_token_a_server_that_requires_sign_in_gets_one_line_naming_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an export or import with no token, refused by a server that requires
    sign-in, ends in a traceback, exits other than 1, or does not name `loom login`."""
    import httpx

    empty_home(monkeypatch, tmp_path)
    real = cli_okf._Client

    def refusing(args: argparse.Namespace, token: str) -> Any:
        made = real(args, token)
        no = httpx.Response(401, json={"detail": {"code": "AUTH_REQUIRED", "message": "no"}})
        made._c = httpx.AsyncClient(
            base_url=args.server_url, transport=httpx.MockTransport(lambda _r: no)
        )
        return made

    monkeypatch.setattr(cli_okf, "_Client", refusing)
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    root = _bundle(tmp_path / "b", [_entry("a")])
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    for argv in (
        ["export", "--namespace", "dst", "--out", str(tmp_path / "out"), "--no-evidence"],
        ["export", "--out", str(tmp_path / "all")],
        ["import", str(root), "--namespace", "dst", "--no-evidence"],
    ):
        args = parser.parse_args([*argv, "--server-url", "http://loom"])
        assert int(args.func(args)) == 1, argv
        err = capsys.readouterr().err
        assert "not signed in; run `loom login" in err and "Traceback" not in err, argv


def test_a_token_that_names_no_org_needs_an_org(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a token without an `org` claim, given no `--org`, is sent with a blank
    org (the server would fill the token's own) rather than refused before any call."""
    with pytest.raises(SystemExit) as refused:
        _run(_bundle(tmp_path / "b", [_entry("a")]), org=None, token=_token(org=None))
    assert refused.value.code == 2 and loom.calls == []
    assert "Could not infer org from the token; pass --org." in capsys.readouterr().err


def test_an_export_ends_with_a_check_command_that_runs(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the export's last line names a command the CLI does not have, one a
    shell splits apart at a space in the folder, or one that does not pass on the folder
    just written, or when a dry run, which writes no folder, names one."""
    loom.put("okf-sync", "a", source_trace="", tags=[], value="v", memory_type="fact")
    capsys.readouterr()
    out = tmp_path / "my memory"
    _export(out)
    last = capsys.readouterr().out.splitlines()[-1]
    words = shlex.split(last.removeprefix("  check with: loom "))
    assert words == ["lint", str(out)]
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(words)
    assert args.func(args) == 0
    planned = parser.parse_args(
        ["export", "--token", _TOKEN, "--org", "acme", "--namespace", "dst"]
        + ["--out", str(tmp_path / "planned"), "--no-evidence", "--dry-run"]
    )
    capsys.readouterr()
    assert planned.func(planned) == 0
    assert "check with" not in capsys.readouterr().out


def test_a_concept_merged_into_another_key_is_counted_apart(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve = loom.post

    async def merges(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.set":
            loom.calls.append((op, body))
            return {"status": "", "conflict_verdict": "merge", "merged_into_key": "kept"}
        return await serve(op, body)

    monkeypatch.setattr(loom, "post", merges)
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("b", pinned=True)])) == 0
    ran = capsys.readouterr()
    assert "0 written, 0 unchanged, 0 failed, 2 merged into another key" in ran.out
    # The row a pinned concept merged into takes no pin from it, so the run says so.
    assert "! semantic/b.md: merged into kept; its pin was not written" in ran.err
    assert "semantic/a.md: merged" not in ran.err


def test_a_pin_stored_on_a_duplicate_is_named_by_every_run(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve = loom.post

    async def duplicates(op: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = await serve(op, body)
        if op != "memory.set":
            return answer
        loom.rows[(body["agent"], "-", body["memory_key"])]["status"] = "duplicate"
        return {"status": "duplicate", "conflict_verdict": "duplicate"}

    monkeypatch.setattr(loom, "post", duplicates)
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b", pinned=True)])
    for counts in ("2 written, 0 unchanged, 0 failed", "0 written, 2 unchanged, 0 failed"):
        assert _run(root) == 0
        ran = capsys.readouterr()
        assert counts in ran.out
        named = "! semantic/b.md: stored as a duplicate of another memory; its pin guards nothing"
        assert named in ran.err
        assert "semantic/a.md" not in ran.err


def test_a_concept_stored_as_a_proposal_is_counted_apart_and_named(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a write the namespace's review rule stored as a proposal counts as
    written, when its key is not named, when the summary is not the last line, or when
    the run exits 1: the server took the write, and nobody is served it yet."""
    serve = loom.post

    async def reviewed(op: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = await serve(op, body)
        if op == "memory.set" and body["memory_key"] != "b":
            return {**answer, "status": "proposed", "advisories": [SET_ADVISORY]}
        return answer

    monkeypatch.setattr(loom, "post", reviewed)
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("b"), _entry("c")])) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-4:-1] == [
        "2 writes are stored as proposals and are served after an admin accepts them "
        "(loom proposals list --namespace dst --org acme):",
        "  a",
        "  c",
    ]
    summary = "3 rows from the bundle into acme/dst: 1 written, 2 stored as proposals, "
    assert out[-1].startswith(summary + "0 unchanged, 0 failed (")


def test_prune_refuses_an_export_into_a_reused_directory(tmp_path: Path, loom: _FakeLoom):
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("gone")])
    _bundle(root, [_entry("a")])  # written over the older bundle: the file of `gone` stays
    assert _run(root, "--prune", "--no-lint") == 2
    assert loom.calls == []


def test_an_export_into_its_last_directory_carries_deletes_to_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # One machine exports into a git checkout, another imports it with --prune.
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    src, dst = _FakeLoom(), _FakeLoom()

    def use(fake: _FakeLoom) -> None:
        monkeypatch.setattr(cli_okf, "_Client", lambda *_a: fake)

    use(src)
    seed = [_entry("a"), _entry("gone"), _entry("moved", memory_type="procedural", value=_STEPS)]
    assert _run(_bundle(tmp_path / "seed", seed), agent="writer-a") == 0
    repo = tmp_path / "repo"
    _export(repo)
    use(dst)
    assert _run(repo, "--prune") == 0
    assert sorted(k for _a, _s, k in dst.rows) == ["a", "gone", "moved"]

    use(src)
    del src.rows[("writer-a", "-", "gone")]
    src.rows[("writer-a", "-", "moved")]["memory_type"] = "preference"
    # a dotfile does not keep the stale index, and stays
    (repo / "procedural" / ".DS_Store").write_text("")
    capsys.readouterr()
    _export(repo, "--dry-run")
    removals = ["procedural/index.md", "procedural/moved.md", "semantic/gone.md"]
    assert "".join(f"  remove {rel}\n" for rel in removals) in capsys.readouterr().out
    assert (repo / "semantic" / "gone.md").exists()
    pointer = _export(repo)
    assert "3 removed" in capsys.readouterr().out
    assert pointer["corpus_digest"] == okf_lint.bundle_digest(okf_lint.read_bundle(repo))
    assert not (repo / "semantic" / "gone.md").exists()
    assert [f.name for f in (repo / "procedural").iterdir()] == [".DS_Store"]
    assert (repo / "preference" / "moved.md").exists()

    use(dst)
    assert _run(repo, "--prune") == 0
    assert {k: r["memory_type"] for (_a, _s, k), r in dst.rows.items()} == {
        "a": "semantic",
        "moved": "preference",
    }


def test_an_export_removes_only_files_loom_wrote_and_only_when_complete(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    assert _run(_bundle(tmp_path / "seed", [_entry("a"), _entry("b"), _entry("c")])) == 0
    # Stored values a file cannot carry as they are: one ending in a newline, one with a
    # line break a reader gets back as \n, and one with no value (so no hash).
    shapes = {"b": "b\n", "crlf": "one\r\ntwo", "unset": None}
    for key, value in shapes.items():
        hashed = "" if value is None else sha256_value(value)
        a = loom.rows[("okf-sync", "-", "a")]
        loom.rows[("okf-sync", "-", key)] = {
            **a,
            "memory_key": key,
            "value": value,
            "content_sha256": hashed,
        }
    repo = tmp_path / "repo"
    _export(repo)
    assert all((repo / "semantic" / f"{key}.md").exists() for key in shapes)
    for key in shapes:
        del loom.rows[("okf-sync", "-", key)]
    mine = {
        "notes.md": "plain notes\n",
        "semantic/broken.md": "---\nloom: [unclosed\n---\nbody\n",
        "semantic/other.md": "---\ntype: Fact\ntitle: Other\n---\nbody\n",
        # valid YAML the concept parser cannot read
        "semantic/odd.md": "---\nverified: true\nsources: 3\n---\nbody\n",
        # a concept another namespace's export wrote
        "semantic/theirs.md": "---\ntype: Fact\nloom:\n  namespace: other\n  memory_key: t\n"
        "  memory_type: semantic\n---\n",
        # a date YAML cannot build
        "semantic/dated.md": "---\ndate: 2024-02-30\n---\nbody\n",
        # an older export kept in a subfolder, and a copy in a folder of its own
        "old/semantic/b.md": (repo / "semantic" / "b.md").read_text(),
        "archive/b.md": (repo / "semantic" / "b.md").read_text(),
        # concepts written by hand, to import next, one naming the namespace
        "semantic/named.md": "---\ntype: Fact\nloom:\n  namespace: dst\n  memory_key: named\n"
        "  memory_type: semantic\n---\nnew rule\n",
        "semantic/new-rule.md": "---\ntype: Fact\nloom:\n  memory_key: new-rule\n"
        "  memory_type: semantic\n---\nbody\n",
        # tags PyYAML refuses with errors other than YAMLError
        "semantic/maybe.md": "---\nx: !!bool maybe\n---\n",
        "semantic/soon.md": "---\nx: !!timestamp soon\n---\n",
        "semantic/blank.md": '---\nx: !!int ""\n---\n',
        # a new concept made from a copy of an exported one
        "semantic/copied.md": (repo / "semantic" / "c.md")
        .read_text()
        .replace("memory_key: c", "memory_key: copied")
        .replace("c fails when", "copied fails when"),
    }
    for rel, text in mine.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    # Short of every row, a missing file says nothing about its row.
    assert "complete" not in _export(repo, "--limit", "1")
    assert (repo / "semantic" / "b.md").exists()
    pointer = _export(repo)
    assert not any((repo / "semantic" / f"{key}.md").exists() for key in shapes)
    assert all((repo / rel).read_text() == text for rel, text in mine.items())
    assert pointer["corpus_digest"] != okf_lint.bundle_digest(okf_lint.read_bundle(repo))  # mine
    for rel in mine:
        (repo / rel).unlink()
    assert pointer["corpus_digest"] == okf_lint.bundle_digest(okf_lint.read_bundle(repo))


def test_a_complete_export_removes_the_evidence_of_rows_that_left(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    assert _run(_bundle(tmp_path / "seed", [_entry("a")])) == 0
    for sid in ("s1", "s2"):
        loom.chunks.append(
            {"session_id": sid, "chunk_index": 0, "content": f"{sid} said a", "memory_keys": ["a"]}
        )
        loom.digests.append({"session_id": sid, "summary_text": f"{sid} digest"})
    repo = tmp_path / "repo"
    _export(repo, evidence=True)
    chunk, digest = repo / "evidence" / "s1" / "00000.md", repo / "digests" / "s1.md"
    assert chunk.exists() and digest.exists()
    # export writes no index in an evidence directory, so one there is someone else's
    notes = chunk.parent / "index.md"
    notes.write_text("my notes\n")
    del loom.chunks[0], loom.digests[0]
    # Without evidence, or with digests past the server's one call, those files stay.
    _export(repo)
    assert chunk.exists() and digest.exists()
    loom.more_digests = True
    _export(repo, evidence=True)
    assert not chunk.exists() and notes.read_text() == "my notes\n"
    assert digest.exists()
    loom.more_digests = False
    _export(repo, evidence=True)
    assert not digest.exists()
    assert (repo / "evidence" / "s2" / "00000.md").exists() and (
        repo / "digests" / "s2.md"
    ).exists()


# ---- `loom export --own`: only what this Loom wrote itself ---------------------------


def _stored(loom: _FakeLoom, agent: str, key: str, trace: str = "", **over: Any) -> None:
    """A row of the fake with the `source_trace` a read serves for it."""
    session_id = over.pop("session_id", "-")
    value = over.pop("value", f"{key} holds while the queue drains.")
    row = {
        "memory_type": "semantic",
        "value": value,
        "tags": [],
        "confidence": 1.0,
        "status": "active",
        "namespace": "dst",
        "source_trace": trace,
        "source_class": "imported" if trace.startswith("okf:") else "asserted",
        "content_sha256": sha256_value(value),
        "verification": "none",
    }
    loom.put(agent, key, session_id, **{**row, **over})


def _concept_keys(root: Path) -> set[str]:
    return {c.memory_key for c in cli_okf._walk_bundle(okf_lint.read_bundle(root))}


def _own_and_copies(loom: _FakeLoom) -> tuple[set[str], set[str]]:
    """Rows this Loom wrote and rows an import wrote, as their keys. Neither the class
    nor the agent tells them apart: a curated document's row is `imported`, a copy can
    declare `derived`, an import without `--agent` writes under the row's own agent, and
    a `memory.set` under an import's agent leaves a row no import wrote."""
    _stored(loom, "me", "stated")
    _stored(loom, "me", "heard", "conversation:thread-1")
    _stored(
        loom, "me", "from-a-document", "curated_doc://handbook#deploys", source_class="imported"
    )
    _stored(loom, "me", "inferred", "memory.consolidate", source_class="derived")
    _stored(loom, "okf-dev-b", "rewritten")
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md")
    _stored(loom, "okf-dev-b", "declared", "okf:semantic/declared.md", source_class="derived")
    _stored(loom, "me", "kept-its-agent", "okf:semantic/kept-its-agent.md")
    own = {"stated", "heard", "from-a-document", "inferred", "rewritten"}
    return own, {"copy", "declared", "kept-its-agent"}


def test_an_own_export_plans_only_the_rows_no_import_wrote(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an own export writes a copy (a plain one, one that declares `derived`,
    one under the agent of this Loom's rows), leaves out a row no import wrote (a curated
    document's, a derived one, one rewritten under the import's agent), reads other than
    an export of every row reads, does not mark the bundle complete, or does not count
    the copies it left out on its summary line."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    own, copies = _own_and_copies(loom)
    whole = tmp_path / "whole"
    _export(whole)
    assert _concept_keys(whole) == own | copies
    reads, loom.calls = loom.calls, []
    capsys.readouterr()

    repo = tmp_path / "own"
    pointer = _export(repo, "--own")
    assert _concept_keys(repo) == own
    assert loom.calls == reads
    assert (pointer["complete"], pointer["concepts"]) == (True, len(own))
    assert pointer["corpus_digest"] == okf_lint.bundle_digest(okf_lint.read_bundle(repo))
    # Five concept files, their type's index, the root index and the log.
    assert capsys.readouterr().out.splitlines()[0] == (
        f"wrote 5 concepts to {repo} (8 new files, 0 changed, 0 unchanged, 0 removed), "
        "3 rows left out as copies (--own)"
    )


def test_an_own_export_leaves_out_a_set_aside_copy_whose_trace_is_served_as_stored(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A server that serves a `source_trace` as it is stored sends a set-aside row's
    behind memory.set_aside's prefix. Fails when an own export tells a copy by the start
    of the trace, and so writes a set-aside copy, or leaves out a set-aside row no import
    wrote."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "stated")
    _stored(loom, "me", "aside", set_aside_trace("conversation:thread-1"))
    copy = set_aside_trace("okf:semantic/aside-copy.md")
    _stored(loom, "okf-dev-b", "aside-copy", copy, source_class="imported")

    repo = tmp_path / "own"
    _export(repo, "--own")
    assert _concept_keys(repo) == {"stated", "aside"}
    # Two concept files, their type's index, the root index and the log.
    assert capsys.readouterr().out.splitlines()[0] == (
        f"wrote 2 concepts to {repo} (5 new files, 0 changed, 0 unchanged, 0 removed), "
        "1 rows left out as copies (--own)"
    )


def test_an_own_export_leaves_out_the_chunks_an_import_wrote_and_those_memory_set_derived(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an own export writes a raw chunk that carries an import's mark or a chunk
    of a `memory.set:` session, an own row's included, or leaves out a chunk this Loom
    wrote: one whose source its writer named, and one stored with the default source,
    which reads `okf-import` and is no mark."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan")
    sources = {
        "sess-named": "transcript:sess-named",
        "sess-default": "okf-import",
        "sess-copied": "okf:evidence/sess-copied/00000.md",
        "memory.set:plan": "memory.set:plan",
    }
    loom.chunks = [
        {"session_id": session, "chunk_index": 0, "content": f"{session} text", "source_url": url}
        for session, url in sources.items()
    ]
    repo = tmp_path / "own"
    _export(repo, "--own", evidence=True)
    exported, _digests = okf_ev.parse_files(okf_lint.read_bundle(repo))
    assert {c.session_id: c.source_url for c in exported} == {
        "sess-named": "transcript:sess-named",
        "sess-default": "okf-import",
    }
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"wrote 1 concepts, 2 raw chunks, 0 session digests to {repo} (")
    assert out[0].endswith(", 0 rows left out as copies (--own)")
    assert out[1] == (
        "  --own left out 2 raw chunk(s) an import wrote or memory.set derived from a value"
    )


def test_an_own_export_carries_a_digest_only_when_every_row_it_repeats_is_this_looms_own(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A digest repeats the rows under its own agent, user and session at the keys of
    `derived_from`. Fails when an own export writes a digest built from a copy, from a
    copy beside a row this Loom wrote, from no row, or from a key that this Loom wrote
    only under another session, or leaves out the digest built from this Loom's rows
    because another agent holds a copy under its key."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan", session_id="s-own")
    _stored(loom, "okf-dev-b", "plan", "okf:semantic/plan.md", session_id="s-own")
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md", session_id="s-copy")
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md", session_id="s-mixed")
    _stored(loom, "okf-dev-b", "rewritten", session_id="s-mixed")
    built_from = {
        "s-own": ("me", ["plan"]),
        "s-copy": ("okf-dev-b", ["copy"]),
        "s-mixed": ("okf-dev-b", ["rewritten", "copy"]),
        "s-none": ("me", []),
        "s-elsewhere": ("me", ["plan"]),
    }
    loom.digests = [
        {
            "session_id": session,
            "agent": agent,
            "user_id": "-",
            "summary_text": f"{session} digest",
            "key_facts": [f"{session} fact"] * len(keys),
            "derived_from": keys,
        }
        for session, (agent, keys) in built_from.items()
    ]
    repo = tmp_path / "own"
    _export(repo, "--own", evidence=True)
    _chunks, exported = okf_ev.parse_files(okf_lint.read_bundle(repo))
    assert [(d.session_id, d.agent, d.derived_from) for d in exported] == [
        ("s-own", "me", ["plan"])
    ]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"wrote 2 concepts, 0 raw chunks, 1 session digests to {repo} (")
    assert out[0].endswith(", 3 rows left out as copies (--own)")
    assert out[1] == (
        "  --own left out 4 session digest(s) not built from this Loom's own rows alone"
    )


@pytest.mark.parametrize("include_high", [False, True], ids=["held_home", "include_high"])
def test_an_own_export_holds_home_the_evidence_linked_to_a_high_row_whoever_wrote_it(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    include_high: bool,
) -> None:
    """A key held home holds its evidence home, whoever wrote the row. Fails when an own
    export writes a chunk this Loom wrote that is linked to a key whose row is `high`, a
    copy's as its own row's, does not count it as held home, or counts the copy among the
    high rows; or when `--include-high` does not write this Loom's high row and the three
    chunks, or writes the copy."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan")
    _stored(loom, "me", "mine", sensitivity="high")
    _stored(loom, "okf-dev-b", "theirs", "okf:semantic/theirs.md", sensitivity="high")
    loom.chunks = [
        {
            "session_id": f"sess-{key}",
            "chunk_index": 0,
            "content": f"A talk about {key}.",
            "source_url": f"transcript:sess-{key}",
            "memory_keys": [key],
        }
        for key in ("plan", "mine", "theirs")
    ]
    repo = tmp_path / "own"
    _export(repo, "--own", *(["--include-high"] if include_high else []), evidence=True)
    exported, _digests = okf_ev.parse_files(okf_lint.read_bundle(repo))
    out = capsys.readouterr().out.splitlines()
    travelled = ["mine", "plan", "theirs"] if include_high else ["plan"]
    assert sorted(key for c in exported for key in c.memory_keys) == travelled
    assert _concept_keys(repo) == ({"plan", "mine"} if include_high else {"plan"})
    counts = "2 concepts, 3 raw chunks" if include_high else "1 concepts, 1 raw chunks"
    assert out[0].startswith(f"wrote {counts}, 0 session digests to {repo} (")
    assert out[0].endswith(", 1 rows left out as copies (--own)")
    held = [line.split(" stayed in the database")[0] for line in out if " stayed in " in line]
    assert held == (
        []
        if include_high
        else [
            "  1 row(s) with sensitivity=high, or no known sensitivity,",
            "  2 raw chunk(s) or session digest(s)",
        ]
    )


def _links(root: Path) -> set[tuple[str, str, str]]:
    """The typed links a bundle carries, each (from_key, relation, to_key). Fails on a
    link that names no concept of the bundle."""
    links, unresolved = okf.resolve_relates_to(cli_okf._walk_bundle(okf_lint.read_bundle(root)))
    assert unresolved == []
    return {(e["from_key"], e["relation"], e["to_key"]) for e in links}


def test_an_own_export_leaves_out_the_links_an_import_wrote(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an own export writes a typed link whose newest row an import wrote, or
    a link to a copy; leaves out a link this Loom wrote between two of its rows, one
    written after an import's row of the same edge included; does not count the import's
    link on its line; or does not mark the bundle's links complete."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    for key in ("plan", "budget", "rota"):
        _stored(loom, "me", key)
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md")
    imported = f"{okf.IMPORT_LINK_MARK}semantic/budget.md"
    loom.link("plan", "budget", "supports", author="me", why="the plan needs the budget")
    loom.link("budget", "rota", "supports", author=loom.author, why=imported)
    loom.link("rota", "plan", "supports", author=loom.author, why=imported)
    loom.link("rota", "plan", "supports", author="me", why="agreed on Monday")
    loom.link("plan", "copy", "supports", author="me", why="the plan cites the copy")
    authored = {("plan", "supports", "budget"), ("rota", "supports", "plan")}
    whole = tmp_path / "whole"
    _export(whole, links=True)
    assert _links(whole) == authored | {
        ("budget", "supports", "rota"),
        ("plan", "supports", "copy"),
    }
    capsys.readouterr()

    repo = tmp_path / "own"
    pointer = _export(repo, "--own", links=True)
    assert _links(repo) == authored
    assert (pointer["complete"], pointer["links_complete"]) == (True, True)
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"wrote 3 concepts, 4 typed edges read to {repo} (")
    assert out[0].endswith(", 1 rows left out as copies (--own)")
    assert out[1] == "  --own left out 1 typed link(s) an import wrote"


def test_an_own_export_stopped_at_a_limit_counts_the_copies_among_the_rows_it_read(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--limit` cuts the listing before any row is left out. Fails when an own export
    with a limit of two writes a row past the two it read, counts a copy it did not
    read, or marks the bundle complete."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "okf-dev-b", "a-copy", "okf:semantic/a-copy.md")
    _stored(loom, "me", "b-mine")
    _stored(loom, "okf-dev-b", "c-copy", "okf:semantic/c-copy.md")
    _stored(loom, "me", "d-mine")
    repo = tmp_path / "own"
    pointer = _export(repo, "--own", "--limit", "2")
    assert _concept_keys(repo) == {"b-mine"} and "complete" not in pointer
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"wrote 1 concepts to {repo} (")
    assert out[0].endswith(", 1 rows left out as copies (--own)")


@pytest.mark.parametrize("dry_run", [False, True], ids=["written", "dry_run"])
def test_an_own_export_names_on_one_line_the_evidence_and_the_links_it_left_out(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    """Fails when an own export that left out a raw chunk, a session digest and a typed
    link does not name the three on one line, once, written or planned."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan")
    _stored(loom, "me", "budget")
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md", session_id="s-copy")
    marked = {"source_url": "okf:evidence/s-copy/00000.md"}
    loom.chunks = [{"session_id": "s-copy", "chunk_index": 0, "content": "s-copy text"} | marked]
    digest = {"session_id": "s-copy", "agent": "okf-dev-b", "summary_text": "s-copy digest"}
    loom.digests = [digest | {"key_facts": ["a fact"], "derived_from": ["copy"]}]
    imported = f"{okf.IMPORT_LINK_MARK}semantic/plan.md"
    loom.link("plan", "budget", "supports", author=loom.author, why=imported)
    repo = tmp_path / "own"
    _export(repo, "--own", *(["--dry-run"] if dry_run else []), evidence=True, links=True)
    out = capsys.readouterr().out.splitlines()
    counts = "2 concepts, 0 raw chunks, 0 session digests, 1 typed edges read"
    copies = ", 1 rows left out as copies (--own)"
    # Two concept files, their type's index, the root index and the log.
    if dry_run:
        assert out[0] == f"would write 5 files ({counts}) to {repo}{copies}"
        assert not repo.exists()
    else:
        assert out[0] == (
            f"wrote {counts} to {repo} (5 new files, 0 changed, 0 unchanged, 0 removed){copies}"
        )
        assert _links(repo) == set()
    left_home = [line for line in out if line.startswith("  --own left out ")]
    assert left_home == [
        "  --own left out 1 raw chunk(s) an import wrote or memory.set derived from a value, "
        "1 session digest(s) not built from this Loom's own rows alone, "
        "1 typed link(s) an import wrote"
    ]
    assert dry_run or out[1] == left_home[0]


def test_own_with_include_tombstoned_is_refused_before_any_read(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """A deleted row carries the trace of its removal, so nothing says who wrote it."""
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    out = tmp_path / "own"
    flags = ["--out", str(out), "--own", "--include-tombstoned"]
    args = parser.parse_args(["export", "--token", _TOKEN, "--namespace", "dst", *flags])
    assert int(args.func(args)) == 2
    assert loom.calls == [] and not out.exists()
    assert capsys.readouterr().err.startswith("--own does not go with --include-tombstoned: ")


@pytest.mark.parametrize("dry_run", [False, True], ids=["written", "dry_run"])
def test_without_own_an_export_writes_every_row_and_its_lines_say_nothing_of_copies(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    """Fails when an export without `--own` leaves out a copy, a marked chunk, a
    `memory.set:` chunk or a digest built from a copy, or prints a line or a count the
    flag adds."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan")
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md", session_id="s-copy")
    sources = {"s-copy": "okf:evidence/s-copy/00000.md", "memory.set:plan": "memory.set:plan"}
    loom.chunks = [
        {"session_id": session, "chunk_index": 0, "content": f"{session} text", "source_url": url}
        for session, url in sources.items()
    ]
    digest = {"session_id": "s-copy", "agent": "okf-dev-b", "summary_text": "s-copy digest"}
    loom.digests = [digest | {"key_facts": ["a fact"], "derived_from": ["copy"]}]
    repo = tmp_path / "whole"
    _export(repo, *(["--dry-run"] if dry_run else []), evidence=True)
    out = capsys.readouterr().out.splitlines()
    counts = "2 concepts, 2 raw chunks, 1 session digests"
    # Two concept files, their type's index, the root index, the log, and the evidence.
    if dry_run:
        assert out[0] == f"would write 8 files ({counts}) to {repo}"
        assert not repo.exists()
    else:
        assert out[0] == (
            f"wrote {counts} to {repo} (8 new files, 0 changed, 0 unchanged, 0 removed)"
        )
        assert _concept_keys(repo) == {"plan", "copy"}
        chunks, digests = okf_ev.parse_files(okf_lint.read_bundle(repo))
        assert {c.session_id for c in chunks} == set(sources)
        assert [d.session_id for d in digests] == ["s-copy"]
    assert not any("--own" in line or "left out" in line for line in out)


def test_an_own_export_into_the_folder_of_a_whole_export_removes_the_copies_files(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A folder that an export of every row wrote holds the copies' files. Fails when an
    own export into it, which read every row, keeps one, when its dry run removes one or
    does not list it, or when the dry run's line does not count the copies left out."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan")
    _stored(loom, "okf-dev-b", "copy", "okf:semantic/copy.md")
    repo = tmp_path / "repo"
    _export(repo)
    copy = repo / "semantic" / "copy.md"
    assert copy.exists()
    capsys.readouterr()

    _export(repo, "--own", "--dry-run")
    planned = capsys.readouterr().out.splitlines()
    # One concept file, its type's index, the root index and the log.
    assert planned[0] == (
        f"would write 4 files (1 concepts) to {repo}, 1 rows left out as copies (--own)"
    )
    assert "  remove semantic/copy.md" in planned and copy.exists()

    pointer = _export(repo, "--own")
    assert ", 1 removed), 1 rows left out as copies (--own)" in capsys.readouterr().out
    assert not copy.exists() and _concept_keys(repo) == {"plan"}
    assert pointer["corpus_digest"] == okf_lint.bundle_digest(okf_lint.read_bundle(repo))


def test_two_looms_that_both_write_exchange_their_own_rows_through_a_folder_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each machine imports the other's folder with an agent of that machine's name and
    `--prune`, then exports its own rows into its folder. Fails when a copy travels back
    to the machine that wrote its row, when a round with nothing changed writes a row or
    changes a concept file, when the folder of a machine that holds copies only (an empty
    bundle) stops the other's import, or when a row deleted by its writer stays on the
    other machine."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    looms = {"dev-a": _FakeLoom(), "dev-b": _FakeLoom()}
    repo = tmp_path / "repo"

    def concept_files() -> dict[str, str]:
        files = okf_lint.read_bundle(repo)
        return {rel: text for rel, text in files.items() if okf.is_concept_path(rel)}

    def turn(machine: str) -> str:
        """`machine`'s run; the summary line of its export."""
        other = "dev-b" if machine == "dev-a" else "dev-a"
        monkeypatch.setattr(cli_okf, "_Client", lambda *_a: looms[machine])
        if (repo / other).is_dir():
            assert _run(repo / other, "--prune", agent=f"okf-{other}") == 0
        capsys.readouterr()
        _export(repo / machine / "dst", "--own")
        return capsys.readouterr().out.splitlines()[0]

    def rows(machine: str) -> dict[tuple[str, str], str]:
        """(agent, key) of each row `machine` holds → its trace."""
        held = looms[machine].rows
        return {(agent, key): row["source_trace"] for (agent, _s, key), row in held.items()}

    _stored(looms["dev-a"], "ana", "a-kept")
    _stored(looms["dev-a"], "ana", "a-deleted")
    assert turn("dev-a").endswith(", 0 rows left out as copies (--own)")
    # dev-b holds copies only: its folder is an empty bundle, which dev-a's import takes.
    assert turn("dev-b").startswith("wrote 0 concepts to ")
    assert turn("dev-a").endswith(", 0 rows left out as copies (--own)")
    assert rows("dev-a") == {("ana", "a-kept"): "", ("ana", "a-deleted"): ""}
    assert rows("dev-b") == {
        ("okf-dev-a", "a-kept"): "okf:semantic/a-kept.md",
        ("okf-dev-a", "a-deleted"): "okf:semantic/a-deleted.md",
    }

    # A round with nothing changed.
    files = concept_files()
    for fake in looms.values():
        fake.calls.clear()
    assert turn("dev-b").endswith(", 2 rows left out as copies (--own)")
    assert turn("dev-a").endswith(", 0 rows left out as copies (--own)")
    assert [fake.writes() for fake in looms.values()] == [[], []]
    assert concept_files() == files

    # dev-a deletes a row it wrote, and dev-b writes one of its own.
    del looms["dev-a"].rows[("ana", "-", "a-deleted")]
    _stored(looms["dev-b"], "ben", "b-new")
    turn("dev-a")
    turn("dev-b")
    turn("dev-a")
    assert rows("dev-a") == {("ana", "a-kept"): "", ("okf-dev-b", "b-new"): "okf:semantic/b-new.md"}
    assert rows("dev-b") == {
        ("okf-dev-a", "a-kept"): "okf:semantic/a-kept.md",
        ("ben", "b-new"): "",
    }
    assert sorted(concept_files()) == [
        "dev-a/dst/semantic/a-kept.md",
        "dev-b/dst/semantic/b-new.md",
    ]


_CALLER_TOKENS = {
    "admin": _TOKEN,
    "member": _TOKEN,
    "scoped": _token(ns_roles={"home": "writer", "quiet": "writer", "work": "writer"}),
    "delegated": _token(creator="user:alice"),
}


@pytest.mark.parametrize("caller", sorted(_CALLER_TOKENS))
def test_every_namespace_comes_back_under_the_identity_it_was_exported_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caller: str
) -> None:
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    src, dst = _Deployment(caller=caller), _Deployment()

    def use(deployment: _Deployment) -> None:
        monkeypatch.setattr(cli_okf, "_Client", lambda *_a: deployment)

    use(src)
    assert _run(_bundle(tmp_path / "w", [_entry("deploy")]), agent="claude", namespace="work") == 0
    home = _bundle(tmp_path / "h", [_entry("lesson")])
    assert (
        _run(home, "--user-id", "alice", "--session-id", "s1", agent="codex", namespace="home") == 0
    )
    src["quiet"]  # a memory namespace with no rows
    repo = tmp_path / "repo"
    _export(repo, namespace=None, token=_CALLER_TOKENS[caller])
    # no code namespace, and none the token holds no role on
    assert sorted(p.name for p in repo.iterdir()) == ["home", "quiet", "work"]
    assert okf_lint.lint_bundle(repo / "home").exit_code == 0

    use(dst)
    assert _run(repo, agent=None, namespace=None) == 0
    restored = {ns: {k: r["user_id"] for k, r in dst[ns].rows.items()} for ns in ("home", "work")}
    assert restored == {
        "home": {("codex", "s1", "lesson"): "alice"},
        "work": {("claude", "-", "deploy"): "-"},
    }
    for ns in ("home", "work"):
        dst[ns].calls.clear()
    assert _run(repo, agent=None, namespace=None) == 0
    assert dst["home"].writes() == dst["work"].writes() == []

    # A machine that follows prunes every namespace, the empty one included.
    follow = _Deployment()
    use(follow)
    assert _run(repo, "--prune", agent="from-laptop", namespace=None) == 0
    assert sorted(k for _a, _s, k in follow["work"].rows) == ["deploy"]

    # One namespace of the folder, and the lint of every one.
    only = _Deployment()
    use(only)
    assert _run(repo, agent=None, namespace="work") == 0
    assert list(only.by_namespace) == ["work"]
    capsys.readouterr()
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    lint = parser.parse_args(["lint", str(repo)])
    assert int(lint.func(lint)) == 0
    assert capsys.readouterr().out.count("root=") == 3
    lint = parser.parse_args(["lint", str(repo), "--json"])
    assert int(lint.func(lint)) == 0
    assert sorted(json.loads(capsys.readouterr().out)) == ["home", "quiet", "work"]

    # Once the source deletes a namespace's last row, the follower's copy goes too.
    use(src)
    src["work"].rows.clear()
    _export(repo, namespace=None, token=_CALLER_TOKENS[caller])
    use(follow)
    assert _run(repo, "--prune", agent="from-laptop", namespace=None) == 0
    assert follow["work"].rows == {}


@pytest.mark.parametrize(
    ("caller", "note", "rc"),
    [
        ("admin", "", 1),  # namespace.list answers 503
        ("admin", "identity: restricted_unread", 1),
        ("admin", "identity: restricted_unverified", 1),
        ("member", "namespace.list_mine: inherited_rows_unread (RuntimeError)", 1),
        ("member", "namespace.list_mine: owners_unread (RuntimeError)", 0),
    ],
)
def test_an_export_of_every_namespace_stops_on_a_listing_that_may_leave_some_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str, note: str, rc: int
) -> None:
    deployment = _Deployment(caller=caller, listing_refused=not note, note=note)
    deployment["work"].put("claude", "deploy")
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: deployment)
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["export", "--token", _TOKEN, "--org", "acme", "--out", str(tmp_path / "repo")]
    )
    assert int(args.func(args)) == rc
    assert (tmp_path / "repo" / "work").exists() == (rc == 0)


def test_every_namespace_does_not_mix_with_one_namespace_export_in_a_folder(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    loom.put("okf-sync", "a")
    repo = tmp_path / "repo"
    _export(repo)  # one namespace's export at the root
    deployment = _Deployment()
    deployment["work"].put("claude", "deploy")
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: deployment)
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(["export", "--token", _TOKEN, "--org", "acme", "--out", str(repo)])
    assert int(args.func(args)) == 2
    assert not (repo / "work").exists()
    # A folder that has come to hold both is not read whole into one namespace.
    _export(repo / "work", namespace="work")
    assert _run(repo, namespace="dst") == 2
    assert deployment["dst"].writes() == []


def test_a_namespace_export_does_not_land_beside_namespace_folders(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    loom.put("okf-sync", "a")
    repo = tmp_path / "repo"
    _export(repo / "work")  # the folder of every namespace holds `work`
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["export", "--token", _TOKEN, "--org", "acme", "--namespace", "dst", "--out", str(repo)]
    )
    assert int(args.func(args)) == 2
    assert not (repo / "index.md").exists()


def test_a_namespace_whose_name_is_no_folder_name_is_refused_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deployment = _Deployment()
    for ns in ("team/alpha", "..", "Work", "work"):
        deployment[ns].put("claude", "deploy")
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: deployment)
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    out = tmp_path / "out" / "repo"
    args = parser.parse_args(["export", "--token", _TOKEN, "--org", "acme", "--out", str(out)])
    assert int(args.func(args)) == 1
    assert sorted(p.name for p in out.iterdir()) == ["work"]
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["repo"]
    assert capsys.readouterr().err.count("not of the naming rule") == 3


def test_an_export_of_an_org_with_no_memory_namespace_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: _Deployment())
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["export", "--token", _TOKEN, "--org", "acme", "--out", str(tmp_path / "repo")]
    )
    assert int(args.func(args)) == 0
    assert "nothing exported" in capsys.readouterr().out


def test_an_export_of_every_namespace_checks_once_and_names_a_quoted_folder_without_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an export of every namespace prints a check line per namespace, one on a
    dry run or when no namespace was exported, when a run without a token leaves out the
    way to export an unlisted namespace by name or a run with one prints it beside a
    listing, or when that way splits apart at a space in the folder."""
    empty_home(monkeypatch, tmp_path)
    deployment = _Deployment()
    for ns in ("local", "work"):
        deployment[ns].put("claude", "deploy")
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: deployment)
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    out = tmp_path / "my memory"
    for flags, checks in (([], 1), (["--dry-run"], 0)):
        args = parser.parse_args(["export", "--out", str(out), *flags])
        assert int(args.func(args)) == 0
        printed = capsys.readouterr().out
        assert printed.count("check with:") == checks and "nothing exported" not in printed
        assert "is not listed" in printed
    args = parser.parse_args(["export", "--token", _TOKEN, "--org", "acme", "--out", str(out)])
    assert int(args.func(args)) == 0
    assert "is not listed" not in capsys.readouterr().out

    refused = _Deployment()
    refused[".."].put("claude", "deploy")
    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: refused)
    args = parser.parse_args(["export", "--token", _TOKEN, "--org", "acme", "--out", str(out)])
    assert int(args.func(args)) == 1
    assert "check with:" not in capsys.readouterr().out

    monkeypatch.setattr(cli_okf, "_Client", lambda *_a: _Deployment())
    args = parser.parse_args(["export", "--out", str(out)])
    assert int(args.func(args)) == 0
    printed = capsys.readouterr().out
    named = printed.split("exports with ", 1)[1].rstrip("\n")
    assert shlex.split(named) == ["--namespace", "NS", "--out", str(out / "NS")]


def test_a_bundle_without_its_root_index_is_one_bundle_not_one_per_type_folder(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    loom.put("okf-sync", "a")
    repo = tmp_path / "repo"
    _export(repo)
    (repo / "index.md").unlink()
    assert (repo / "semantic" / "index.md").is_file()
    assert cli_okf._bundles(repo, "dst") == [("dst", repo)]

    # A hand-written root index above the namespace folders does not make one bundle.
    folder = tmp_path / "every"
    _bundle(folder / "work", [_entry("a")])
    (folder / "index.md").write_text("# Our memory\n")
    assert cli_okf._bundles(folder, None) == [("work", folder / "work")]


def test_a_bundle_coming_home_writes_only_what_was_edited(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    for key in ("a", "b"):
        # rows written in this Loom, not by an import
        body = {
            "agent": "claude",
            "user_id": "alice",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "confidence": 1.0,
            "source_trace": "mcp:loom_memory_set",
            "value": f"{key} holds",
            "tags": ["lesson"],
            # b names a source, which its file carries as `sources:`
            **({"source_resource_id": "doc://runbook"} if key == "b" else {}),
        }
        asyncio.run(loom.post("memory.set", body))
    # b's stored value ends in a newline, which its file cannot carry
    loom.rows[("claude", "-", "b")].update(
        value="b holds\n", content_sha256=sha256_value("b holds\n")
    )
    repo = tmp_path / "repo"
    _export(repo)
    loom.calls.clear()
    assert _run(repo, agent=None) == 0
    assert loom.writes() == []
    assert loom.rows[("claude", "-", "a")]["source_class"] == "asserted"
    edited = repo / "semantic" / "a.md"
    edited.write_text(edited.read_text().replace("a holds", "a holds twice"))
    assert _run(repo, agent=None) == 0
    assert loom.writes() == ["memory.set"]
    row = loom.rows[("claude", "-", "a")]
    assert (row["value"], row["user_id"], row["source_class"]) == (
        "a holds twice",
        "alice",
        "imported",
    )
    # b's file stops naming its source: one write, which leaves the row without one
    named = "sources:\n- resource: doc://runbook\n  id: src\n"
    sourced = repo / "semantic" / "b.md"
    assert named in sourced.read_text()
    sourced.write_text(sourced.read_text().replace(named, ""))
    loom.calls.clear()
    assert _run(repo, agent=None) == 0
    sent = [b for op, b in loom.calls if op == "memory.set"]
    assert [b["memory_key"] for b in sent] == ["b"] and "source_resource_id" not in sent[0]
    assert loom.rows[("claude", "-", "b")]["source_resource_id"] == ""


def test_a_bundle_coming_home_leaves_a_row_changed_since_the_export(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ("a", "b", "c", "d"):  # rows written in this Loom, not by an import
        loom.put("claude", key, value=f"{key} holds", memory_type="semantic", confidence=1.0)
        loom.rows[("claude", "-", key)].update(
            source_trace="mcp:loom_memory_set",
            tags=["lesson"],
            content_sha256=sha256_value(f"{key} holds"),
            updated_at="2026-09-01T00:00:00",
        )
    # d names a source, which its file carries as `sources:`; c's file names none
    loom.rows[("claude", "-", "d")]["source_resource_id"] = "doc://runbook"
    repo = tmp_path / "repo"
    _export(repo)
    assert "doc://runbook" in (repo / "semantic" / "d.md").read_text()
    # After the export an agent revises b, c gains a source and d loses its own, and
    # someone edits a's file.
    loom.rows[("claude", "-", "b")].update(tags=["lesson", "revised"], updated_at="2026-09-02")
    loom.rows[("claude", "-", "c")].update(
        source_resource_id="doc://handbook", updated_at="2026-09-02"
    )
    loom.rows[("claude", "-", "d")].update(source_resource_id="", updated_at="2026-09-02")
    edited = repo / "semantic" / "a.md"
    edited.write_text(edited.read_text().replace("a holds", "a holds twice"))
    loom.calls.clear()
    assert _run(repo, "--dry-run", agent=None) == 1
    assert "(0 unchanged, 3 changed in Loom since the export)" in capsys.readouterr().out
    assert loom.writes() == []
    assert _run(repo, agent=None) == 1
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.set"] == ["a"]
    assert loom.rows[("claude", "-", "b")]["tags"] == ["lesson", "revised"]
    sources = {key: loom.rows[("claude", "-", key)]["source_resource_id"] for key in "cd"}
    assert sources == {"c": "doc://handbook", "d": ""}
    err = capsys.readouterr().err
    for key in "bcd":
        line = f"semantic/{key}.md: changed in Loom since the export, not written: export again"
        assert line in err


def test_a_bundle_coming_home_leaves_a_row_only_the_server_tagged_since_the_export(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row no import wrote, whose only change since the export is a tag the
    server owns (the row was set aside), counts as changed in Loom, which exits 1, or is
    written."""
    loom.put("claude", "a", value="a holds", memory_type="semantic", confidence=1.0)
    loom.rows[("claude", "-", "a")].update(
        source_trace="mcp:loom_memory_set",
        tags=["lesson"],
        content_sha256=sha256_value("a holds"),
        updated_at="2026-09-01T00:00:00",
    )
    repo = tmp_path / "repo"
    _export(repo)
    # After the export the row is set aside: the server's tags and a later `updated_at`.
    loom.rows[("claude", "-", "a")].update(tags=["lesson", *_SET_ASIDE], updated_at="2026-09-02")
    loom.calls.clear()
    assert _run(repo, agent=None) == 0
    assert loom.writes() == []
    assert loom.rows[("claude", "-", "a")]["tags"] == ["lesson", *_SET_ASIDE]
    said = capsys.readouterr()
    assert "0 written, 1 unchanged, 0 failed" in said.out
    assert "changed in Loom since the export" not in said.err


def test_identity_flags_without_an_agent_are_refused(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a")])
    for flags in (("--user-id", "u"), ("--session-id", "s"), ("--keep-sessions",)):
        assert _run(root, *flags, agent=None) == 2
    assert _run(root, agent=None, namespace=None) == 2  # a bundle names no namespace to land in
    assert loom.calls == []


def test_prune_needs_an_explicit_agent(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root, "--prune", agent=None) == 2
    assert _run(root, "--prune", agent="") == 2
    assert loom.calls == []


def test_two_bundles_in_one_namespace_never_prune_each_other(tmp_path: Path, loom: _FakeLoom):
    assert _run(_bundle(tmp_path / "a" / "kb", [_entry("from-a")]), agent="sync-a") == 0
    root_b = _bundle(tmp_path / "b" / "kb", [_entry("from-b")])
    assert _run(root_b, "--prune", agent="sync-b") == 0
    assert "memory.delete_version" not in loom.writes()
    assert ("sync-a", "-", "from-a") in loom.rows


def test_prune_dry_run_skips_and_counts_rows_another_token_wrote(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a")])) == 0
    loom.put("okf-sync", "theirs", source_trace="okf:other/x.md", tags=[], actor="human:bob")
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "would delete" not in out
    assert "0 would be pruned (1 kept: written by another writer under this --agent" in out


def test_prune_keeps_a_row_replaced_between_its_read_and_the_delete(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    post = loom.post

    async def replace_after_read(op: str, body: dict[str, Any]) -> dict[str, Any]:
        res = await post(op, body)
        if _prune_read(op, body):  # another writer lands between prune's read and delete
            loom.put("okf-sync", "gone", source_trace="okf:b/x.md", tags=[], actor="human:bob")
        return res

    monkeypatch.setattr(loom, "post", replace_after_read)
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert loom.rows[("okf-sync", "-", "gone")]["actor"] == "human:bob"
    assert "0 pruned (1 kept:" in capsys.readouterr().out


_OLDER_TARGET = (
    "memory.delete_version → HTTP 422 UNKNOWN_ARGUMENT: the target is older than this "
    "client: its memory.delete_version takes no withdraw_version, so it cannot remove a "
    "copy without refusing its text. Nothing was deleted; upgrade the target, then import "
    "again"
)


def test_a_target_without_the_withdrawal_deletes_nothing_and_each_line_says_why(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a prune that a target without `withdraw_version` refuses (422
    `UNKNOWN_ARGUMENT` per copy, nothing written) exits 0, is not counted as failed for
    each copy, removes a copy or refuses its text, is sent again without the field, holds
    back the run's writes, or prints the server's guess at a misspelling in place of the
    cause."""
    entries = [_entry("a"), _entry("gone-1"), _entry("gone-2")]
    assert _run(_bundle(tmp_path / "1" / "b", entries)) == 0
    loom.older_server = True
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a"), _entry("new")]), "--prune") == 1
    out = capsys.readouterr()
    assert out.err.splitlines() == [
        f"  ✗ prune gone-1: {_OLDER_TARGET}",
        f"  ✗ prune gone-2: {_OLDER_TARGET}",
    ]
    assert "1 written, 1 unchanged, 0 failed (" in out.out and "0 pruned (2 failed)" in out.out
    sent = [body for op, body in loom.calls if op == "memory.delete_version"]
    assert [(b["memory_key"], b["withdraw_version"]) for b in sent] == [
        ("gone-1", True),
        ("gone-2", True),
    ]
    assert {("okf-sync", "-", "gone-1"), ("okf-sync", "-", "gone-2")} <= set(loom.rows)
    assert loom.refused == set()


def test_a_target_in_a_rolling_upgrade_deletes_nothing_and_its_line_says_so(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a prune the target holds back until every replica serves a withdrawal
    (503 `rollout_incomplete`) exits 0, is counted as pruned or kept, removes the copy,
    is sent again or without the field, or prints anything but the server's own reason."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    serve = loom.post
    held = OverloadedError(
        machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
    )

    async def rolling(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.delete_version" and body.get("withdraw_version"):
            loom.calls.append((op, body))
            raise _refusal(op, 503, held)
        return await serve(op, body)

    monkeypatch.setattr(loom, "post", rolling)
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 1
    out = capsys.readouterr()
    assert out.err.splitlines() == [
        "  ✗ prune gone: memory.delete_version → HTTP 503 OVERLOADED: "
        f"{machines.ROLLOUT_INCOMPLETE}"
    ]
    assert "0 pruned (1 failed)" in out.out
    sent = [body for op, body in loom.calls if op == "memory.delete_version"]
    assert [(b["memory_key"], b["withdraw_version"]) for b in sent] == [("gone", True)]
    assert ("okf-sync", "-", "gone") in loom.rows and loom.refused == set()


def test_a_run_with_no_copy_to_prune_passes_a_target_without_the_withdrawal(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a pruning import whose bundle still holds every copy sends a delete to
    a target without `withdraw_version`, or exits 1 against it: only a run with a copy to
    prune meets that refusal."""
    entries = [_entry("a"), _entry("b")]
    assert _run(_bundle(tmp_path / "1" / "b", entries)) == 0
    loom.older_server = True
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", entries), "--prune") == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert "0 written, 2 unchanged, 0 failed (" in out.out and ", 0 pruned" in out.out
    assert [op for op, _body in loom.calls if op == "memory.delete_version"] == []
    assert len(loom.rows) == 2


@pytest.mark.parametrize(
    "detail",
    [
        {"code": "UNKNOWN_ARGUMENT", "ignored_args": ["dry_run"]},
        {"code": "UNKNOWN_ARGUMENT", "ignored_args": 5},
        {"code": "VALIDATION_FAILED", "ignored_args": ["withdraw_version"]},
    ],
)
def test_only_a_refused_withdraw_version_reads_as_an_older_target(detail: dict[str, Any]) -> None:
    """Fails when a refusal that is not the 422 `UNKNOWN_ARGUMENT` naming
    `withdraw_version` loses the server's own line to the older-target one."""
    raw = json.dumps({"detail": detail}).encode()
    refused = cli_okf._OpRefused("memory.delete_version → HTTP 422", raw)
    assert cli_okf._not_withdrawn(refused) == ""
    assert cli_okf._not_withdrawn(RuntimeError("memory.delete_version → no answer")) == ""


def test_prune_keeps_a_row_read_without_a_version(tmp_path: Path, loom: _FakeLoom) -> None:
    # Nothing to name in memory.delete_version: the copy is kept.
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    del loom.rows[("okf-sync", "-", "gone")]["version"]
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert "memory.delete_version" not in loom.writes()
    assert ("okf-sync", "-", "gone") in loom.rows


def test_prune_deletes_a_copy_whose_key_is_shaped_like_a_chunk_id(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    # memory.get reads a `chunk:` key from the chunk table; prune reads with bulk_get, which
    # answers the row stored under the key itself, so such a copy is pruned like any other.
    key = "chunk:memory.set:x:0"
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry(key)])) == 0
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert ("okf-sync", "-", key) not in loom.rows


def test_prune_keeps_a_copy_bulk_get_answered_with_a_parent(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A chunk-shaped key no row holds any more reads its parent fact: not this copy.
    key = "chunk:memory.set:x:0"
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry(key)])) == 0
    post = loom.post

    async def parent_answers(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await post(op, body)
        if _prune_read(op, body):
            out["results"][key]["resolved_from"] = key
        return out

    monkeypatch.setattr(loom, "post", parent_answers)
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert "memory.delete_version" not in loom.writes()


def test_only_an_export_that_read_every_row_is_marked_complete(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("c")])) == 0
    assert _export(tmp_path / "all")["complete"] is True
    assert _export(tmp_path / "under", "--limit", "10")["complete"] is True
    assert "complete" not in _export(tmp_path / "part", "--limit", "1")
    # a limit equal to the row count read every row
    assert _export(tmp_path / "exact", "--limit", "2")["complete"] is True
    # deleted rows stay in such a bundle, so it never drives a prune
    assert "complete" not in _export(tmp_path / "tomb", "--include-tombstoned")
    # only the two left unmarked say they are not complete, and why
    out = capsys.readouterr().out
    assert out.count("not marked complete") == 2 and "stopped at --limit 1" in out
    assert "--include-tombstoned keeps deleted rows" in out


def test_a_complete_export_carries_rows_the_source_marked_duplicate(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Left out, a key that turns duplicate after the first sync would be pruned from the copy.
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("c")])) == 0
    loom.rows[("okf-sync", "-", "c")]["status"] = "duplicate"
    pointer = _export(tmp_path / "out")
    assert pointer["complete"] is True and pointer["concepts"] == 2


_LIST = ["memory_type", "source_trace", "tags", "confidence", "valid_at", "pinned"]
_BULK = ["valid_to", "source_class", "content_sha256", "entities", "source_resource_id"]


@pytest.mark.parametrize(
    ("read", "field"),
    [("_LIVE_FIELDS", f) for f in _LIST] + [("_BULK_FIELDS", f) for f in _BULK],
    ids=lambda v: str(v),
)
def test_a_field_the_import_does_not_read_would_rewrite_every_row(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch, read: str, field: str
) -> None:
    # The fake returns only the fields asked for, so the reads must name each one compared.
    entry = _entry("a", valid_to="2026-12-01T00:00:00", source_class="derived", pinned=True)
    entry["source_resource_id"] = "doc://runbook"
    root = _bundle(tmp_path / "b", [entry])
    assert _run(root) == 0
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    monkeypatch.setattr(cli_okf, read, [f for f in getattr(cli_okf, read) if f != field])
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == ["memory.set"]


def test_a_second_import_of_a_pinned_bundle_writes_nothing(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a", pinned=True, files=["src/retry.py", "Makefile"])])
    assert _run(root) == 0
    row = loom.rows[("okf-sync", "-", "a")]
    assert (row["pinned"], row["files"]) == (True, ["src/retry.py", "Makefile"])
    row["files"] = ["makefile", "src/retry.py"]  # order and case are no change
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []
    row["pinned"] = False
    assert _run(root) == 0
    assert loom.writes() == ["memory.set"]


def test_a_bundle_without_the_mark_leaves_the_pin(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root) == 0
    loom.rows[("okf-sync", "-", "a")].update(pinned=True, files=["src/retry.py"])
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_files_are_asked_for_only_when_the_bundle_has_them(tmp_path: Path, loom: _FakeLoom) -> None:
    def asked(root: Path) -> bool:
        assert _run(root) == 0  # writes the row the next run reads
        loom.calls.clear()
        assert _run(root) == 0
        (read,) = [b for op, b in loom.calls if op == "memory.bulk_get"]
        return "files" in read["fields"]

    assert not asked(_bundle(tmp_path / "1", [_entry("a")]))
    assert asked(_bundle(tmp_path / "2", [_entry("a", files=["src/retry.py"]), _entry("b")]))


def test_the_source_is_asked_for_of_every_bundle_in_the_one_read_by_key(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when the read by key of the rows the listing returned does not ask for
    `source_resource_id`, whether or not a concept of the bundle names a source (a concept
    that stopped naming one could not be told from its copy); when the field takes a call
    of its own; or when a bundle that names no source, over rows that hold none, sends a
    write."""

    def asked(root: Path) -> list[list[str]]:
        assert _run(root) == 0  # writes the rows the next run reads
        loom.calls.clear()
        assert _run(root) == 0
        assert loom.writes() == []
        return [b["fields"] for op, b in loom.calls if op == "memory.bulk_get"]

    assert asked(_bundle(tmp_path / "1", [_entry("a"), _entry("b")])) == [_BULK]
    assert {row["source_resource_id"] for row in loom.rows.values()} == {""}
    sourced = _entry("a", source_resource_id="doc://runbook")
    assert asked(_bundle(tmp_path / "2", [sourced, _entry("b")])) == [_BULK]
    with_files = [sourced, _entry("b", files=["src/retry.py"])]
    assert asked(_bundle(tmp_path / "3", with_files)) == [[*_BULK, "files"]]


def test_an_emptied_list_of_files_clears_the_rows(tmp_path: Path, loom: _FakeLoom) -> None:
    root = _bundle(tmp_path / "b", [_entry("a", files=["src/retry.py"])])
    assert _run(root) == 0
    concept = root / "semantic" / "a.md"
    listed = "  files:\n  - src/retry.py\n"
    assert listed in concept.read_text()
    concept.write_text(concept.read_text().replace(listed, "  files: []\n"))
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == ["memory.set"]
    assert loom.rows[("okf-sync", "-", "a")]["files"] == []


def test_an_edited_body_adds_the_file_it_names(tmp_path: Path, loom: _FakeLoom) -> None:
    value = "Retries stop after 3 attempts."
    entry = _entry("a", value=value, content_sha256=sha256_value(value), files=["src/retry.py"])
    root = _bundle(tmp_path / "b", [entry])
    concept = root / "semantic" / "a.md"
    concept.write_text(concept.read_text().replace("3 attempts", "3 attempts, see src/backoff.py"))
    assert _run(root) == 0
    assert loom.rows[("okf-sync", "-", "a")]["files"] == ["src/retry.py", "src/backoff.py"]
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_pins_are_written_after_other_rows_and_before_duplicates(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    # A pinned row refuses a later write of its key by another agent that does not pin, and
    # a duplicate written before it would take its place.
    rows = [
        _entry("a", status="duplicate"),
        _entry("b", agent="first", pinned=True),
        _entry("b", agent="second", value="b is slow when the disk is full."),
        _entry("c"),
    ]
    assert _run(_bundle(tmp_path / "b", rows), agent=None) == 0
    sent = [(b["memory_key"], b["agent"]) for op, b in loom.calls if op == "memory.set"]
    assert sent == [("b", "second"), ("c", "writer-a"), ("b", "first"), ("a", "writer-a")]


@pytest.mark.parametrize("pinned", [True, False], ids=["pinned", "unpinned"])
def test_a_shared_row_is_written_before_a_users_row_with_its_text(
    tmp_path: Path, loom: _FakeLoom, pinned: bool
) -> None:
    # A shared write is judged against every user's rows, so it would merge into alice's.
    text = "Never raise the attempts above 3."
    rows = [
        _entry("a", value=text, user_id="alice", pinned=pinned),
        _entry("z", value=text, pinned=pinned),
    ]
    assert _run(_bundle(tmp_path / "b", rows), agent=None) == 0
    sent = [(b["memory_key"], b["user_id"]) for op, b in loom.calls if op == "memory.set"]
    assert sent == [("z", "-"), ("a", "alice")]


@pytest.mark.parametrize(
    ("other", "pin", "first"),
    [
        ({}, {}, "pin"),
        ({"value": "never raise the attempts above 3"}, {}, "pin"),
        ({"user_id": "alice"}, {}, "pin"),
        ({"user_id": "alice"}, {"user_id": "alice"}, "pin"),
        ({}, {"user_id": "alice"}, "other"),
        ({"memory_key": "pin", "agent": "writer-b"}, {}, "other"),
        ({"value": "Never raise the attempts above 5."}, {}, "other"),
    ],
    ids=["text", "canonical", "shared-pin", "one-user", "shared-row", "same-key", "other-text"],
)
def test_a_concept_the_pinned_one_would_merge_into_is_written_after_it(
    tmp_path: Path, loom: _FakeLoom, other: dict[str, Any], pin: dict[str, Any], first: str
) -> None:
    # The target merges a write into a row with its text under another key, among the rows
    # of the user the write names, or all of them when it names none.
    text = "Never raise the attempts above 3."
    rows = [
        _entry("other", **{"value": text, **other}),
        _entry("pin", value=text, pinned=True, **pin),
    ]
    assert _run(_bundle(tmp_path / "b", rows), agent=None) == 0
    sent = ["pin" if b.get("pinned") else "other" for op, b in loom.calls if op == "memory.set"]
    assert sent == (["pin", "other"] if first == "pin" else ["other", "pin"])


def _pin_refuses_every_set(loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch) -> None:
    serve = loom.post

    async def refuses(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.set":
            raw = json.dumps({"detail": pin_guard.pinned_refusal("a", "").detail}).encode()
            raise cli_okf._OpRefused(f"{op} → HTTP 409 PINNED_CONFLICT", raw)
        return await serve(op, body)

    monkeypatch.setattr(loom, "post", refuses)


@pytest.mark.parametrize(
    ("status", "edited", "counted"),
    [
        ("duplicate", False, "0 failed, 1 merged into another key"),
        ("duplicate", True, "1 failed ("),
        ("active", False, "1 failed ("),
    ],
)
def test_a_duplicate_a_pin_refuses_is_a_failure_only_once_edited(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    edited: bool,
    counted: str,
) -> None:
    _pin_refuses_every_set(loom, monkeypatch)
    value = "Retries stop after 3 attempts."
    entry = _entry("a", value=value, content_sha256=sha256_value(value), status=status)
    root = _bundle(tmp_path / "b", [entry])
    if edited:
        concept = root / "semantic" / "a.md"
        concept.write_text(concept.read_text().replace("3 attempts", "5 attempts"))
    assert _run(root) == ("1 failed" in counted)
    out = capsys.readouterr().out
    assert f"0 written, 0 unchanged, {counted}" in out
    assert ("skipped semantic/a.md: a pinned memory refuses this duplicate" in out) == (
        "1 merged" in counted
    )


@pytest.mark.parametrize(
    ("changed", "counted"),
    [
        ({"tags": ["lesson", "queue"]}, "1 unchanged, 0 failed"),
        ({"value": "Retries stop after 5 attempts."}, "0 unchanged, 1 failed ("),
        ({"pinned": True}, "0 unchanged, 1 failed ("),
    ],
    ids=["tags", "text", "pin"],
)
def test_a_change_a_pin_refuses_fails_the_run_unless_the_row_has_the_text(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: dict[str, Any],
    counted: str,
) -> None:
    assert _run(_bundle(tmp_path / "1", [_entry("a")])) == 0
    _pin_refuses_every_set(loom, monkeypatch)
    capsys.readouterr()
    failed = _run(_bundle(tmp_path / "2", [_entry("a", **changed)]))
    out = capsys.readouterr().out
    assert f"0 written, {counted}" in out
    assert failed == ("1 failed" in counted)
    assert ("skipped semantic/a.md: a pinned memory refuses" in out) == (not failed)


def test_verify_re_attests_a_row_whose_new_tags_a_pin_refuses(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A person verified the memory at the source after the first copy, which adds a tag.
    assert _run(_bundle(tmp_path / "1", [_entry("a")])) == 0
    _pin_refuses_every_set(loom, monkeypatch)
    loom.calls.clear()
    verified = _entry("a", verification="human", verified_by="human:alice@example.com")
    assert _run(_bundle(tmp_path / "2", [verified]), "--verify") == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.verify"] == ["a"]


def test_a_concept_with_a_source_is_unchanged_while_its_row_holds_that_source(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a concept that names a source (`sources:`) is sent again although its
    row holds its text, metadata and source, which stores a version and reinforces the row
    on every run; when it is not counted as unchanged; or when a concept whose source
    changed is not sent, does not reach the row, or is sent again on the run after."""
    root = _bundle(tmp_path / "1", [_entry("a", source_resource_id="doc://runbook"), _entry("b")])
    assert _run(root) == 0
    held = {row: dict(stored) for row, stored in loom.rows.items()}
    assert held[("okf-sync", "-", "a")]["source_resource_id"] == "doc://runbook"
    for _ in range(2):
        loom.calls.clear()
        capsys.readouterr()
        assert _run(root) == 0
        assert loom.writes() == [] and loom.rows == held
        assert "0 written, 2 unchanged, 0 failed (" in capsys.readouterr().out
    moved = [_entry("a", source_resource_id="doc://handbook"), _entry("b")]
    root = _bundle(tmp_path / "2", moved)
    loom.calls.clear()
    assert _run(root) == 0
    assert _sets(loom) == [("a", None)]
    assert loom.rows[("okf-sync", "-", "a")]["source_resource_id"] == "doc://handbook"
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_a_concept_that_stops_naming_a_source_is_sent_once_and_its_copy_holds_none(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a concept whose `sources:` left the bundle is counted as unchanged over a
    copy that still holds the source, which would keep it there until another change of the
    concept cleared it; when the write carries a source, or leaves one on the copy; or when
    the run after it sends the concept again."""
    first = [_entry("a", source_resource_id="doc://runbook"), _entry("b")]
    assert _run(_bundle(tmp_path / "1", first)) == 0
    assert loom.rows[("okf-sync", "-", "a")]["source_resource_id"] == "doc://runbook"
    root = _bundle(tmp_path / "2", [_entry("a"), _entry("b")])
    loom.calls.clear()
    assert _run(root) == 0
    sent = [b for op, b in loom.calls if op == "memory.set"]
    assert [b["memory_key"] for b in sent] == ["a"] and "source_resource_id" not in sent[0]
    assert loom.rows[("okf-sync", "-", "a")]["source_resource_id"] == ""
    loom.calls.clear()
    capsys.readouterr()
    assert _run(root) == 0
    assert loom.writes() == []
    assert "0 written, 2 unchanged, 0 failed (" in capsys.readouterr().out


def test_a_target_that_does_not_serve_the_source_by_key_is_not_written_once_it_lists_a_row(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an import writes to a target whose memory.bulk_get refuses
    `source_resource_id` (422) once its listing returns a row of the bundle, where the
    import cannot tell an unchanged row from a changed one, in place of exiting 1 before
    any write; with no source named in the bundle. Or when a first import, which lists no
    row and so does not ask for the field, is not written there."""
    serve = loom.post
    refusal = "memory.bulk_get → HTTP 422 VALIDATION_FAILED: fields"

    async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.bulk_get" and "source_resource_id" in body["fields"]:
            loom.calls.append((op, body))
            raise RuntimeError(refusal)
        return await serve(op, body)

    monkeypatch.setattr(loom, "post", post)
    assert _run(_bundle(tmp_path / "1", [_entry("a")])) == 0
    assert _sets(loom) == [("a", None)]
    loom.calls.clear()
    capsys.readouterr()
    changed = [_entry("a", tags=["lesson", "queue"]), _entry("b")]
    assert _run(_bundle(tmp_path / "2", changed)) == 1
    assert loom.writes() == []
    assert capsys.readouterr().err == f"cannot read acme/dst: {refusal}\n"


def _failing(
    loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch, failing_op: str, key: str = ""
) -> None:
    """`failing_op` answers 503 from now on, for `key` alone when one is named."""
    serve = loom.post

    async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == failing_op and key in ("", body.get("memory_key")):
            loom.calls.append((op, body))
            raise RuntimeError(f"{op} → 503")
        return await serve(op, body)

    monkeypatch.setattr(loom, "post", post)


@pytest.mark.parametrize(("org", "target"), [("acme", "acme/dst"), (None, "namespace dst")])
def test_a_target_that_cannot_be_read_exits_1_before_any_write(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    org: str | None,
    target: str,
) -> None:
    _failing(loom, monkeypatch, "memory.list")
    assert _run(_bundle(tmp_path / "b", [_entry("a")]), org=org) == 1
    assert loom.writes() == []
    assert capsys.readouterr().err == f"cannot read {target}: memory.list → 503\n"


@pytest.mark.parametrize("failing_op", ["memory.set", "memory.link", "memory.delete_version"])
def test_a_failed_write_exits_1(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch, failing_op: str
) -> None:
    edge = {"from_key": "a", "to_key": "c", "relation": "supports", "author": "x"}
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    _failing(loom, monkeypatch, failing_op)
    root = _bundle(tmp_path / "2" / "b", [_entry("a", value="new"), _entry("c")], edges=[edge])
    assert _run(root, "--prune") == 1


def _deleted_at_the_target(loom: _FakeLoom, key: str) -> None:
    """The import's copy of `key` is deleted at the target: the row goes and its text is
    refused."""
    loom.refused.add(loom.rows.pop(("okf-sync", "-", key))["value"])


_SKIPPED_A = "  skipped semantic/a.md: refused by a previous deletion"


def test_a_concept_a_prune_removed_is_written_again_when_it_returns(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a concept that the import's own prune removed, and that returns to the
    bundle with the same text, is not written by the next run (refused, skipped or
    counted as failed), gets no row, or is sent again by the run after: a prune withdraws
    the copy and refuses no text."""
    both = [_entry("a"), _entry("b")]
    assert _run(_bundle(tmp_path / "1" / "b", both), "--prune") == 0
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("b")]), "--prune") == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"] == ["a"]
    assert [key for (_agent, _session, key) in loom.rows] == ["b"]
    root = _bundle(tmp_path / "3" / "b", both)
    capsys.readouterr()
    assert _run(root, "--prune") == 0
    printed = capsys.readouterr()
    assert printed.err == "" and "skipped" not in printed.out
    counts = "1 written, 1 unchanged, 0 failed (0 flagged conflicted"
    assert f"2 rows from the bundle into acme/dst: {counts}" in printed.out
    assert ", 0 pruned" in printed.out
    assert loom.rows[("okf-sync", "-", "a")]["value"] == _entry("a")["value"]
    loom.calls.clear()
    assert _run(root, "--prune") == 0
    assert loom.writes() == []


def test_a_dry_run_lists_a_deleted_copy_among_the_rows_it_would_write(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run sends the write of a concept that holds no live row, which
    alone meets the target's refusal, or leaves it out of the rows it would write."""
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")])
    assert _run(root) == 0
    _deleted_at_the_target(loom, "a")
    loom.calls.clear()
    capsys.readouterr()
    assert _run(root, "--dry-run") == 0
    printed = capsys.readouterr()
    assert loom.writes() == [] and printed.err == ""
    assert "  semantic/a.md → semantic:a " in printed.out
    assert "dry run: 1 of 2 rows (1 unchanged)" in printed.out


def test_a_deleted_copy_beside_a_failed_write_exits_1_and_counts_both(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a run that could not write a concept exits 0 because another one was
    refused by a previous deletion, or when its last line leaves either count out."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a")])) == 0
    _failing(loom, monkeypatch, "memory.set", key="new")
    _deleted_at_the_target(loom, "a")
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a"), _entry("new")])) == 1
    printed = capsys.readouterr()
    assert printed.err.splitlines() == ["  ✗ semantic/new.md: memory.set → 503"]
    assert _SKIPPED_A in printed.out.splitlines()
    counts = "0 written, 0 unchanged, 1 failed, 1 refused by a previous deletion ("
    assert f"2 rows from the bundle into acme/dst: {counts}" in printed.out


def test_a_failed_evidence_batch_exits_1_and_stays_out_of_the_row_count(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def evidence_fails(*_a: Any) -> dict[str, int]:
        keys = ("chunks_written", "links_written", "digests_written", "skipped", "edited")
        return dict.fromkeys((*keys, "forgotten", "copied"), 0) | {"failed": 64}

    monkeypatch.setattr(cli_okf, "_walk_evidence", lambda _root: ([object()], []))
    monkeypatch.setattr(cli_okf, "_import_evidence", evidence_fails)
    assert _run(_bundle(tmp_path / "b", [_entry("a")])) == 1
    out = capsys.readouterr().out
    assert "64 FAILED" in out
    assert "1 written, 0 unchanged, 0 failed" in out


def _with_evidence_of_a_deleted_copy(tmp_path: Path, loom: _FakeLoom) -> Path:
    """A bundle of concepts `a` and `b` imported once, the copy of `a` then deleted at the
    target, and the bundle again with its evidence: a chunk of session s1 and the default
    session's digest of `a`, which both quote its text, and a chunk of session s2 that
    does not."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("b")])) == 0
    text = loom.rows[("okf-sync", "-", "a")]["value"]
    _deleted_at_the_target(loom, "a")
    root = _bundle(tmp_path / "2" / "b", [_entry("a"), _entry("b")])
    chunks = [
        okf_ev.ChunkRecord(session_id="s1", chunk_index=0, content=f"The user said: {text}"),
        okf_ev.ChunkRecord(session_id="s2", chunk_index=0, content="Another session."),
    ]
    digest = okf_ev.DigestRecord("-", text, key_facts=[text], derived_from=["a"])
    for rel, file_text in okf_ev.plan_files(chunks, [digest]).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(file_text)
    return root


_REFUSED_ROWS = "0 written, 1 unchanged, 0 failed, 1 refused by a previous deletion ("


def test_evidence_that_holds_a_deleted_text_is_counted_apart_and_fails_no_run(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a chunk or a digest the target left out for a text deleted there makes
    a run exit 1, is counted as failed or among the skipped, is not printed with its
    file in the words of a refused concept, or is not counted on the evidence line as
    refused by a previous deletion, on the first run or the next, and when the chunk
    beside it in the call is not written."""
    root = _with_evidence_of_a_deleted_copy(tmp_path, loom)
    for _ in range(2):
        loom.evidence_written.clear()
        capsys.readouterr()
        assert _run(root) == 0
        printed = capsys.readouterr()
        assert printed.err == ""
        assert loom.evidence_written == [("s2", 0)]
        evidence = (
            "1/2 raw chunks (0 links), 0/1 session digests re-embedded by the server, "
            "2 refused by a previous deletion"
        )
        lines = printed.out.splitlines()
        skipped = [line for line in lines if line.startswith("  skipped ")]
        assert skipped == [
            _SKIPPED_A,
            "  skipped evidence/s1/00000.md: refused by a previous deletion",
            "  skipped digests/untitled.md: refused by a previous deletion",
        ]
        assert lines.index(skipped[-1]) < lines.index(f"  evidence: {evidence}")
        assert f"2 rows from the bundle into acme/dst: {_REFUSED_ROWS}" in printed.out


def test_a_target_that_fails_a_whole_evidence_call_for_a_deleted_text_fails_the_run(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an evidence call the target refuses whole for a text deleted there (a
    server a release behind) is counted as refused by a previous deletion, or leaves the
    exit code 0: the answer names no item, so every item of the call counts as failed."""
    root = _with_evidence_of_a_deleted_copy(tmp_path, loom)
    loom.drops_refused_evidence = False
    capsys.readouterr()
    assert _run(root) == 1
    printed = capsys.readouterr()
    refusal = "HTTP 422 VALIDATION_FAILED: The value is refused by a previous deletion"
    failed = f"  ✗ import_evidence batch: memory.import_evidence → {refusal}"
    assert printed.err.splitlines() == [failed, failed]  # the chunks' call, then the digest's
    assert loom.evidence_written == []
    evidence = "0/2 raw chunks (0 links), 0/1 session digests re-embedded by the server, 3 FAILED"
    assert f"  evidence: {evidence}" in printed.out.splitlines()
    assert f"2 rows from the bundle into acme/dst: {_REFUSED_ROWS}" in printed.out


def test_a_refused_chunk_is_printed_with_the_file_the_bundle_holds(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refused chunk is printed with the path an export gives its session
    and index, where the bundle holds it in another file: the reader looks for the file
    to take out of the bundle."""
    root = _with_evidence_of_a_deleted_copy(tmp_path, loom)
    (root / "evidence" / "moved").mkdir()
    (root / "evidence/s1/00000.md").rename(root / "evidence/moved/note.md")
    capsys.readouterr()
    assert _run(root) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "  skipped evidence/moved/note.md: refused by a previous deletion" in lines
    assert not any("evidence/s1/" in line for line in lines)


@pytest.mark.parametrize(
    ("quotes", "named", "written", "counted"),
    [
        pytest.param(
            False,
            ["one of evidence/s1/00000.md, evidence/s1/copy.md"],
            [("s1", 0), ("s2", 0)],
            "2/3 raw chunks (0 links), 0/1 session digests re-embedded by the server, 2",
            id="one of the two refused",
        ),
        pytest.param(
            True,
            ["evidence/s1/00000.md", "evidence/s1/copy.md"],
            [("s2", 0)],
            "1/3 raw chunks (0 links), 0/1 session digests re-embedded by the server, 3",
            id="both refused",
        ),
    ],
)
def test_a_refused_chunk_at_an_index_two_files_hold_is_printed_with_no_file_the_target_wrote(
    tmp_path: Path,
    loom: _FakeLoom,
    capsys: pytest.CaptureFixture[str],
    quotes: bool,
    named: list[str],
    written: list[tuple[str, int]],
    counted: str,
) -> None:
    """Fails when two files of the bundle hold one session and index and the import
    prints one of them alone as skipped where the target left out one chunk and wrote
    the other (the answer names the index, not the file), prints fewer or more lines
    than the target left out, or does not print each file where it left out both."""
    root = _with_evidence_of_a_deleted_copy(tmp_path, loom)
    refused = (root / "evidence/s1/00000.md").read_text()
    plain = okf_ev.ChunkRecord(session_id="s1", chunk_index=0, content="Another text.")
    (root / "evidence/s1/copy.md").write_text(refused if quotes else okf_ev.chunk_to_file(plain))
    capsys.readouterr()
    assert _run(root) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("  skipped ")] == [
        _SKIPPED_A,
        *(f"  skipped {name}: refused by a previous deletion" for name in named),
        "  skipped digests/untitled.md: refused by a previous deletion",
    ]
    assert loom.evidence_written == written
    assert f"  evidence: {counted} refused by a previous deletion" in lines


def test_the_evidence_line_names_a_refused_item_once() -> None:
    """Fails when an item the target left out for a deleted text is counted twice on the
    evidence line: the target counts it among its `skipped` and names it apart."""
    ev = dict.fromkeys(("links_written", "digests_written", "edited", "copied", "failed"), 0)
    ev |= {"chunks_written": 1, "skipped": 3, "forgotten": 1}
    assert cli_okf._evidence_line(ev, 4, 0, 0) == (
        "  evidence: 1/4 raw chunks (0 links), 0/0 session digests re-embedded by the "
        "server, 2 skipped, 1 refused by a previous deletion"
    )


def test_the_evidence_line_names_the_digests_not_sent_apart_from_the_skipped() -> None:
    """Fails when a digest the import did not send is counted among the skipped, which
    are the items the target skipped, or is left off the line or its total."""
    keys = ("chunks_written", "links_written", "edited", "forgotten", "copied", "failed")
    ev = dict.fromkeys(keys, 0) | {"digests_written": 1, "skipped": 1}
    assert cli_okf._evidence_line(ev, 0, 4, 2) == (
        "  evidence: 0/0 raw chunks (0 links), 1/4 session digests re-embedded by the "
        "server, 2 digest(s) not sent, 1 skipped"
    )


def test_the_evidence_line_names_a_copied_item_apart_from_the_skipped() -> None:
    """Fails when an item the target left out for its copied text is counted among the
    skipped, which are the items the target skipped for no reason it names, or is left
    off the line."""
    keys = ("links_written", "digests_written", "edited", "forgotten", "failed")
    ev = dict.fromkeys(keys, 0) | {"chunks_written": 1, "skipped": 3, "copied": 2}
    assert cli_okf._evidence_line(ev, 4, 0, 0) == (
        "  evidence: 1/4 raw chunks (0 links), 0/0 session digests re-embedded by the "
        "server, 1 skipped, 2 left out as copied text"
    )


def test_an_import_names_each_copied_item_it_was_refused_by_its_file_and_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a chunk or digest the target left out for its copied text is not named
    by its bundle file with the reason, in the loop that names a refused one, or is not
    counted apart."""
    chunk = okf_ev.ChunkRecord("s", 1, "text", file="evidence/s/00001.md")
    digest = okf_ev.DigestRecord("s", "Digest.", agent="okf-sync", file="digests/s.md")

    class Target:
        async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
            if body.get("chunks"):
                return {"skipped": 1, "copied_chunks": ["s:1"]}
            return {"skipped": 1, "copied_digests": ["s"]}

    args = argparse.Namespace(namespace="dst", agent="okf-sync", user_id="-")
    run = cli_okf._import_evidence(Target(), "acme", args, [chunk], [digest])  # type: ignore[arg-type]
    totals = asyncio.run(run)
    assert (totals["copied"], totals["forgotten"], totals["skipped"]) == (2, 0, 2)
    reason = "copied from outside Loom, and this namespace would read it as its own"
    assert capsys.readouterr().out.splitlines() == [
        f"  skipped evidence/s/00001.md: {reason}",
        f"  skipped digests/s.md: {reason}",
    ]


def test_an_export_writes_the_class_each_item_names_and_an_import_sends_it_back(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom export` writes in a raw chunk's or a session digest's `loom:`
    block another class than the server named, '' for Loom's own included, or writes one
    for an item the server named none (a server a release behind), or when `loom import`
    sends back another class than the file names, or a class for a file that names none:
    the target reads an item that names no class as copied, and '' as Loom's own."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    _stored(loom, "me", "plan")
    named = {"own": "", "copied": "imported", "older": None}

    def classed(item: dict[str, Any], cls: str | None) -> dict[str, Any]:
        return item if cls is None else item | {"source_class": cls}

    loom.chunks = [
        classed({"session_id": s, "chunk_index": 0, "content": f"{s} text"}, cls)
        for s, cls in named.items()
    ]
    loom.digests = [
        classed({"session_id": s, "summary_text": f"{s} digest.", "derived_from": ["plan"]}, cls)
        for s, cls in named.items()
    ]
    repo = tmp_path / "out"
    _export(repo, evidence=True)
    bundle = okf_lint.read_bundle(repo)
    chunks, digests = okf_ev.parse_files(bundle)
    assert {c.session_id: c.source_class for c in chunks} == named
    assert {d.session_id: d.source_class for d in digests} == named
    blocks = [text for path, text in bundle.items() if "older" in path]
    assert len(blocks) == 2 and not any("source_class" in text for text in blocks)
    loom.calls.clear()
    args = argparse.Namespace(namespace="dst", agent="okf-sync", user_id="-")
    asyncio.run(cli_okf._import_evidence(loom, "acme", args, chunks, digests))  # type: ignore[arg-type]
    bodies = [body for op, body in loom.calls if op == "memory.import_evidence"]
    sent = [item for body in bodies for item in (body.get("chunks") or [])]
    assert {c["session_id"]: c["source_class"] for c in sent} == named
    sent = [item for body in bodies for item in (body.get("digests") or [])]
    assert {d["session_id"]: d["source_class"] for d in sent} == named


def _sent_digests(loom: _FakeLoom) -> list[tuple[str, list[str]]]:
    """(the agent of the call, the sessions of its digests) of each
    `memory.import_evidence` call that carries a digest, in the order sent."""
    return [
        (body["agent"], [d["session_id"] for d in body["digests"]])
        for op, body in loom.calls
        if op == "memory.import_evidence" and body.get("digests")
    ]


def _bundle_with_digests(root: Path, agents: Sequence[str | None]) -> Path:
    """A bundle of concept `a`, a raw chunk and, for each of `agents` in turn, the row
    `k<n>` of session `s<n>` and that session's digest, which repeats the row, in files
    that name that agent, or no agent for None."""
    rows = [(f"k{n}", f"s{n}", agent or "") for n, agent in enumerate(agents, 1)]
    _bundle(root, [_entry("a"), *(_entry(k, agent=a, session_id=s) for k, s, a in rows)])
    chunks = [okf_ev.ChunkRecord(session_id="s1", chunk_index=0, content="The user said so.")]
    files = okf_ev.plan_files(chunks, [])
    for n, (key, session, agent) in enumerate(rows, 1):
        digest = okf_ev.DigestRecord(session, f"Digest {n}.", agent=agent, derived_from=[key])
        files[digest.path] = okf_ev.digest_to_file(digest)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


@pytest.mark.parametrize(
    ("agents", "agent", "calls"),
    [
        pytest.param(
            ("ben", "ana", "ben"),
            None,
            [("ana", ["s2"]), ("ben", ["s1", "s3"])],
            id="two agents",
        ),
        pytest.param(("ana", "ana"), None, [("ana", ["s1", "s2"])], id="one agent"),
        pytest.param(
            ("ben", "-"),
            None,
            [("-", ["s2"]), ("ben", ["s1"])],
            id="a digest of rows written under the agent -",
        ),
        pytest.param(
            ("ben", None),
            None,
            [("ben", ["s1"]), ("okf-import", ["s2"])],
            id="a file that names no agent",
        ),
        pytest.param(
            ("ben", "ana", "-", None),
            "okf-sync",
            [("okf-sync", ["s1", "s2", "s3", "s4"])],
            id="--agent given",
        ),
        pytest.param((), None, [], id="no digests"),
    ],
)
def test_an_import_sends_each_session_digest_under_its_own_agent_unless_it_names_one(
    tmp_path: Path,
    loom: _FakeLoom,
    capsys: pytest.CaptureFixture[str],
    agents: tuple[str | None, ...],
    agent: str | None,
    calls: list[tuple[str, list[str]]],
) -> None:
    """Fails when an import with no `--agent` sends a session digest under another agent
    than the one its file names, `-` included, or than `okf-import` for a file that names
    none: the target stores a digest under the agent of its call and looks there for the
    rows the digest repeats, and such an import writes each row under the agent its
    concept names. Fails also when one agent's digests go in two calls or the calls are
    not in the order of the agents' names, when an import with `--agent` sends a digest
    under another agent than that one, when a bundle with no digest sends a digest call,
    when the raw chunk goes under another agent than `okf-import` or `--agent`, or when
    the evidence line does not count the digests of every call. The ids `--agent given`
    and `no digests` are controls: neither depends on the agent a digest's file names."""
    root = _bundle_with_digests(tmp_path / "b", agents)
    # `--agent` puts a row in its own session, where its digest is stored, only when told.
    assert _run(root, *(["--keep-sessions"] if agent else []), agent=agent) == 0
    assert _sent_digests(loom) == calls
    bodies = [body for op, body in loom.calls if op == "memory.import_evidence"]
    assert [body["agent"] for body in bodies if body.get("chunks")] == [agent or "okf-import"]
    count = len(agents)
    line = (
        "  evidence: 1/1 raw chunks (0 links), "
        f"{count}/{count} session digests re-embedded by the server"
    )
    assert line in capsys.readouterr().out.splitlines()


def test_the_digests_of_one_agent_past_the_cap_go_in_a_second_call_of_that_agent(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when the digests of one agent past the cap of a call go in the call of
    another agent, in one call with the others, or in no call: one digest more than the
    cap under one agent, beside one of another agent, are three calls."""
    cap = okf_ev.IMPORT_MAX_ITEMS
    root = _bundle_with_digests(tmp_path / "b", ["ana"] * (cap + 1) + ["ben"])
    assert _run(root, agent=None) == 0
    calls = _sent_digests(loom)
    assert [(agent, len(sessions)) for agent, sessions in calls] == [
        ("ana", cap),
        ("ana", 1),
        ("ben", 1),
    ]
    sent = {session for _, sessions in calls[:2] for session in sessions}
    assert sent == {f"s{n}" for n in range(1, cap + 2)}
    assert calls[2][1] == [f"s{cap + 2}"]


def test_a_digest_call_the_target_refuses_leaves_the_other_agents_digests_sent_and_counted(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when, of the digest calls an import with no `--agent` sends, one the target
    refuses whole keeps the next agent's call from being sent, takes the digests that
    call wrote off the evidence line, is not counted as failed, or leaves the exit
    code 0."""
    root = _bundle_with_digests(tmp_path / "b", ("ana", "ben", "ben"))
    loom.refused.add("Digest 1.")
    loom.drops_refused_evidence = False
    assert _run(root, agent=None) == 1
    printed = capsys.readouterr()
    assert _sent_digests(loom) == [("ana", ["s1"]), ("ben", ["s2", "s3"])]
    assert len([line for line in printed.err.splitlines() if "import_evidence batch" in line]) == 1
    evidence = "1/1 raw chunks (0 links), 2/3 session digests re-embedded by the server, 1 FAILED"
    assert f"  evidence: {evidence}" in printed.out.splitlines()


def test_an_import_with_no_agent_sends_no_evidence_call_when_told_to_skip_it(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when `--no-evidence` sends a chunk or a digest of an import with no
    `--agent`. A control: the flag keeps the evidence out of the import, whatever the
    agent its digests are sent under."""
    root = _bundle_with_digests(tmp_path / "b", ("ben", "ana"))
    assert _run(root, "--no-evidence", agent=None) == 0
    assert [op for op, _ in loom.calls if op == "memory.import_evidence"] == []


@pytest.mark.parametrize(
    ("deleted", "skipped", "counted"),
    [
        pytest.param(("ana",), ["digests/s1.md"], "1/2", id="one left out"),
        pytest.param(
            ("ana", "ben"), ["digests/s1.md", "digests/s1-ben.md"], "0/2", id="both left out"
        ),
    ],
)
def test_a_digest_left_out_in_its_agents_call_is_printed_with_its_own_file(
    tmp_path: Path,
    loom: _FakeLoom,
    capsys: pytest.CaptureFixture[str],
    deleted: tuple[str, ...],
    skipped: list[str],
    counted: str,
) -> None:
    """Fails when, of two digest files of one session under two agents, one the target
    leaves out for a text deleted there is printed as `one of` the two files: the answer
    names a session, and the call that left the digest out carried one file of it."""
    rows = [_entry(f"k-{agent}", agent=agent, session_id="s1") for agent in ("ana", "ben")]
    root = _bundle(tmp_path / "b", rows)
    (root / "digests").mkdir()
    for name, agent in (("s1", "ana"), ("s1-ben", "ben")):
        text = "A deleted text." if agent in deleted else f"A text {agent} keeps."
        digest = okf_ev.DigestRecord("s1", text, agent=agent, derived_from=[f"k-{agent}"])
        (root / "digests" / f"{name}.md").write_text(okf_ev.digest_to_file(digest))
    loom.refused.add("A deleted text.")
    assert _run(root, agent=None) == 0
    lines = capsys.readouterr().out.splitlines()
    assert _sent_digests(loom) == [("ana", ["s1"]), ("ben", ["s1"])]
    assert [line for line in lines if line.startswith("  skipped ")] == [
        f"  skipped {name}: refused by a previous deletion" for name in skipped
    ]
    evidence = f"0/0 raw chunks (0 links), {counted} session digests re-embedded by the server"
    assert f"  evidence: {evidence}, {len(skipped)} refused by a previous deletion" in lines


_OWN_TRACE = "mcp:loom_memory_set"
_Row = tuple[str, str, str, str]


def _planned(agent: str, user_id: str, session_id: str, *keys: str) -> set[_Row]:
    """The rows a bundle plans at `keys` (`k1` and `k2` when none is named) under one
    agent, user and session."""
    return {(agent, user_id, session_id, key) for key in keys or ("k1", "k2")}


@pytest.mark.parametrize(
    ("flags", "digest", "keep", "held", "sent"),
    [
        pytest.param(
            {}, {}, _planned("ana", "-", "s1"), {}, True, id="its rows planned, no own row"
        ),
        pytest.param(
            {}, {}, _planned("ana", "-", "s1", "k1"), {}, False, id="a key not in the bundle"
        ),
        pytest.param(
            {}, {"derived_from": []}, _planned("ana", "-", "s1"), {}, False, id="it names no row"
        ),
        pytest.param(
            {}, {}, _planned("ben", "-", "s1"), {}, False, id="its rows under another agent"
        ),
        pytest.param(
            {},
            {"agent": ""},
            _planned("okf-import", "-", "s1"),
            {},
            True,
            id="a file that names no agent, its rows under okf-import",
        ),
        pytest.param(
            {"agent": "okf-sync"},
            {},
            _planned("okf-sync", "-", "-"),
            {},
            False,
            id="--agent, its rows in the default session",
        ),
        pytest.param(
            {"agent": "okf-sync"},
            {},
            _planned("okf-sync", "-", "s1"),
            {},
            True,
            id="--agent with --keep-sessions",
        ),
        pytest.param(
            {"agent": "okf-sync", "session_id": "s9"},
            {},
            _planned("okf-sync", "-", "s9"),
            {},
            False,
            id="--session-id names another session",
        ),
        pytest.param(
            {"agent": "okf-sync", "user_id": "al"},
            {},
            _planned("okf-sync", "al", "s1"),
            {},
            True,
            id="--user-id, its rows under that user",
        ),
        pytest.param(
            {"agent": "okf-sync"},
            {"user_id": "al"},
            _planned("okf-sync", "-", "s1"),
            {},
            False,
            id="a digest of another user than the import's",
        ),
        pytest.param(
            {"agent": "okf-sync", "user_id": "-"},
            {"user_id": "al"},
            _planned("okf-sync", "-", "s1"),
            {},
            False,
            id="--user-id -, a digest of a user",
        ),
        pytest.param(
            {},
            {"user_id": "al"},
            _planned("ana", "al", "s1"),
            {},
            True,
            id="a user's digest, its rows theirs",
        ),
        pytest.param(
            {},
            {},
            _planned("ana", "-", "s1"),
            {("ana", "-", "s1", "later"): _OWN_TRACE},
            False,
            id="an own row outside the bundle",
        ),
        pytest.param(
            {},
            {},
            _planned("ana", "-", "s1"),
            {("ana", "-", "s1", "k1"): _OWN_TRACE},
            False,
            id="an own row the bundle holds",
        ),
        pytest.param(
            {},
            {},
            _planned("ana", "-", "s1"),
            {("ana", "-", "s1", "k1"): "okf:semantic/k1.md"},
            True,
            id="a copy",
        ),
        pytest.param(
            {},
            {},
            _planned("ana", "-", "s1"),
            {("ben", "-", "s1", "later"): _OWN_TRACE},
            True,
            id="another agent's own row",
        ),
        pytest.param(
            {},
            {},
            _planned("ana", "-", "s1"),
            {("ana", "al", "s1", "later"): _OWN_TRACE},
            True,
            id="another user's own row",
        ),
        pytest.param(
            {},
            {},
            _planned("ana", "-", "s1"),
            {("ana", "-", "s2", "later"): _OWN_TRACE},
            True,
            id="another session's own row",
        ),
    ],
)
def test_an_import_sends_a_digest_with_its_rows_into_a_session_the_target_did_not_write_in(
    flags: dict[str, str],
    digest: dict[str, Any],
    keep: set[_Row],
    held: dict[_Row, str],
    sent: bool,
) -> None:
    """A digest of `ana`'s session `s1` that repeats the rows `k1` and `k2`, or one that
    differs from it as `digest` says. Fails when the import sends it though it names no
    row, though the bundle does not plan each row it names under the agent, user and
    session the target would store the digest under, or though the target holds a live
    row no import wrote under them; or when it does not send the digest for a copy
    there, or for an own row of another agent, user or session. The identity is the
    agent of the call (`--agent`, else the one the digest's file names, else
    `okf-import`), the user the import names (`-` names none) else the digest's, and
    the digest's session, whatever session `--session-id` puts the rows in."""
    base = {
        "session_id": "s1",
        "summary_text": "Two.",
        "agent": "ana",
        "derived_from": ["k1", "k2"],
    }
    record = okf_ev.DigestRecord(**(base | digest))
    args = argparse.Namespace(**({"agent": None, "user_id": None, "session_id": None} | flags))
    live = {row: {"source_trace": trace} for row, trace in held.items()}
    split = cli_okf._split_digests([record], args, live, keep)
    assert split == (([record], []) if sent else ([], [record]))


def _bundle_with_two_sessions(root: Path) -> Path:
    """A bundle of `writer-a`'s rows `a`, in the default session, and `b`, in session
    `s1`, with a digest of each session that repeats its row."""
    _bundle(root, [_entry("a"), _entry("b", session_id="s1")])
    for session, key in (("-", "a"), ("s1", "b")):
        text = f"Digest of {key}."
        digest = okf_ev.DigestRecord(session, text, agent="writer-a", derived_from=[key])
        (root / digest.path).parent.mkdir(exist_ok=True)
        (root / digest.path).write_text(okf_ev.digest_to_file(digest))
    return root


@pytest.mark.parametrize(
    ("flags", "agent", "own", "calls", "counted"),
    [
        pytest.param((), None, None, [("writer-a", ["s1", "-"])], "2/2", id="no --agent"),
        pytest.param((), "okf-sync", None, [("okf-sync", ["-"])], "1/2", id="--agent"),
        pytest.param(
            ("--keep-sessions",),
            "okf-sync",
            None,
            [("okf-sync", ["s1", "-"])],
            "2/2",
            id="--agent with --keep-sessions",
        ),
        pytest.param(
            ("--session-id", "s1"),
            "okf-sync",
            None,
            [("okf-sync", ["s1"])],
            "1/2",
            id="--agent with --session-id",
        ),
        pytest.param(
            (), "okf-sync", ("okf-sync", "-"), [], "0/2", id="--agent, an own row under it"
        ),
        pytest.param(
            (),
            None,
            ("writer-a", "s1"),
            [("writer-a", ["-"])],
            "1/2",
            id="no --agent, an own row in a session",
        ),
    ],
)
def test_an_import_counts_the_digests_it_does_not_send_and_prints_no_line_for_one(
    tmp_path: Path,
    loom: _FakeLoom,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    agent: str | None,
    own: tuple[str, str] | None,
    calls: list[tuple[str, list[str]]],
    counted: str,
) -> None:
    """Fails when an import sends a digest whose row it writes in another session than
    the digest's (`--agent` puts every row in the default session, or in the one
    `--session-id` names, unless `--keep-sessions`), or the digest of a session in which
    the target holds a row no import wrote; when it does not send a digest whose row it
    writes in the digest's own session; or when a digest it does not send is left off
    the evidence line, is counted there among the skipped, which are the target's, is
    printed with a line of its own, or makes the run exit 1."""
    root = _bundle_with_two_sessions(tmp_path / "b")
    if own:
        loom.put(own[0], "edited", session_id=own[1], source_trace=_OWN_TRACE)
    assert _run(root, *flags, agent=agent) == 0
    lines = capsys.readouterr().out.splitlines()
    assert _sent_digests(loom) == calls
    assert [line for line in lines if line.startswith("  skipped ")] == []
    not_sent = 2 - sum(len(sessions) for _, sessions in calls)
    evidence = f"0/0 raw chunks (0 links), {counted} session digests re-embedded by the server"
    assert (
        f"  evidence: {evidence}" + (f", {not_sent} digest(s) not sent" if not_sent else "")
        in lines
    )


def test_a_dry_run_counts_the_digests_the_import_would_send(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run counts a digest the import would not send among those that
    would be written, does not say how many it would not send, says so of a bundle whose
    digests it would all send, or sends a chunk or a digest: under `--agent` the import
    sends the digest of the default session and not the one of session `s1`, and with
    `--keep-sessions` both."""
    root = _bundle_with_two_sessions(tmp_path / "b")
    assert _run(root, "--dry-run", agent="okf-sync") == 0
    written = ", 0 raw chunks and 1 session digests would be written to acme/dst"
    assert f"{written}, 1 digest(s) would not be sent, " in capsys.readouterr().out
    assert _run(root, "--dry-run", "--keep-sessions", agent="okf-sync") == 0
    assert "would not be sent" not in capsys.readouterr().out
    assert [op for op, _ in loom.calls if op == "memory.import_evidence"] == []


def test_every_chunk_an_import_sends_carries_the_mark_of_its_file_and_not_the_origin_value(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """Fails when a raw chunk is sent with the `source_url` its file holds or with none,
    or when its mark is not `okf:` and the path of its file inside the bundle, the form
    of a concept's `source_trace`: for a chunk whose origin named a source, one whose
    origin named none and one in a file moved by hand, on the first run and the next.
    Fails also when a call names a `source_trace`: the target reads it only for a chunk
    without a `source_url`, and no chunk goes without one."""
    root = _bundle(tmp_path / "b", [_entry("a")])
    origin = "memory.set_from_messages:conv-26:session_3"
    chunks = [
        okf_ev.ChunkRecord(session_id="s1", chunk_index=0, content="First.", source_url=origin),
        okf_ev.ChunkRecord(session_id="s1", chunk_index=1, content="Second.", source_url=origin),
        okf_ev.ChunkRecord(session_id="s 2", chunk_index=7, content="Third."),
    ]
    for rel, file_text in okf_ev.plan_files(chunks, []).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(file_text)
    (root / "evidence" / "moved").mkdir()
    (root / "evidence/s1/00001.md").rename(root / "evidence/moved/note.md")
    for _ in range(2):
        loom.calls.clear()
        assert _run(root) == 0
        bodies = [body for op, body in loom.calls if op == "memory.import_evidence"]
        sent = {
            (c["session_id"], c["chunk_index"]): c["source_url"]
            for body in bodies
            for c in body["chunks"]
        }
        assert sent == {
            ("s1", 0): "okf:evidence/s1/00000.md",
            ("s1", 1): "okf:evidence/moved/note.md",
            ("s 2", 7): "okf:evidence/s-2/00007.md",
        }
        assert origin not in json.dumps(bodies)
        assert not any("source_trace" in body for body in bodies)
    assert loom.rows[("okf-sync", "-", "a")]["source_trace"] == "okf:semantic/a.md"


def test_a_bundle_coming_home_marks_the_chunks_its_namespace_wrote_unless_evidence_is_skipped(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an import into the namespace its bundle was exported from sends a chunk
    that namespace wrote with the source it is stored with there, or sends none: every
    import writes every chunk of its bundle. Fails also when `--no-evidence` sends a
    chunk, or when either run writes the unedited concept beside it."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    own = {"agent": "claude", "user_id": "-", "session_id": "-", "memory_key": "a"}
    own |= {"memory_type": "semantic", "confidence": 1.0, "source_trace": "mcp:loom_memory_set"}
    asyncio.run(loom.post("memory.set", {**own, "value": "a holds", "tags": ["lesson"]}))
    chunk = {"session_id": "s1", "chunk_index": 0, "content": "s1 said a", "memory_keys": ["a"]}
    loom.chunks.append({**chunk, "source_url": "notes:own"})
    repo = tmp_path / "repo"
    _export(repo, evidence=True)
    assert "source_url: notes:own\n" in (repo / "evidence/s1/00000.md").read_text()
    marked = [("s1", 0, "okf:evidence/s1/00000.md")]
    for flags, sent in ((("--no-evidence",), []), ((), marked)):
        loom.calls.clear()
        assert _run(repo, *flags, agent=None) == 0
        assert loom.writes() == []
        bodies = [body for op, body in loom.calls if op == "memory.import_evidence"]
        chunks = [c for body in bodies for c in body["chunks"]]
        assert [(c["session_id"], c["chunk_index"], c["source_url"]) for c in chunks] == sent


def test_a_chunk_at_the_longest_bundle_path_is_sent_and_built_into_its_row_whole() -> None:
    """Fails when the import cuts or leaves off the mark of a chunk whose file sits at the
    longest path Linux takes (4,095 bytes), or when memory.import_evidence refuses the
    call for it or builds its row with another value: the field has no length bound of
    its own."""
    from server.memory.app.evidence_transfer import _chunk_row

    file = "/".join(["evidence", *(["d" * 255] * 15), "f" * 243 + ".md"])
    assert len(file) == 4095
    sent: list[dict[str, Any]] = []

    class Target:
        async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
            sent.append(body)
            return {"chunks_written": len(body["chunks"])}

    chunk = okf_ev.ChunkRecord(session_id="s1", chunk_index=0, content="A note.", file=file)
    args = argparse.Namespace(namespace="dst", agent="okf-sync", user_id="-")
    run = cli_okf._import_evidence(Target(), "acme", args, [chunk], [])  # type: ignore[arg-type]
    totals = asyncio.run(run)
    assert (totals["chunks_written"], totals["failed"]) == (1, 0)
    taken = OPERATIONS_BY_NAME["memory.import_evidence"].input_model.model_validate(sent[0])
    row = _chunk_row(taken, taken.chunks[0], None, "fake-embed", _NOW)
    assert row["source_url"] == f"okf:{file}"


def test_a_key_renamed_in_the_source_with_its_text_unchanged_is_pruned_and_written_in_one_run(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a pruning import writes a renamed key before it prunes the old copy (the
    write would merge into that copy), when the write under the new key is refused,
    skipped or counted as failed, when the run leaves the old copy or no row under the new
    key, or when the dry run before it does not list the old copy to delete and the new
    key to write."""
    serve = loom.post

    async def merges_into_a_live_copy(op: str, body: dict[str, Any]) -> dict[str, Any]:
        # memory.set folds a value another live key already holds into that key's row.
        if op == "memory.set" and any(
            r["memory_key"] != body["memory_key"] and r.get("value") == body["value"]
            for r in loom.rows.values()
        ):
            loom.calls.append((op, body))
            return {"status": "", "conflict_verdict": "merge"}
        return await serve(op, body)

    assert _run(_bundle(tmp_path / "1" / "b", [_entry("x", value="same fact")])) == 0
    monkeypatch.setattr(loom, "post", merges_into_a_live_copy)
    root = _bundle(tmp_path / "2" / "b", [_entry("y", value="same fact")])
    capsys.readouterr()
    assert _run(root, "--prune", "--dry-run") == 0
    preview = capsys.readouterr().out
    assert "  would delete x\n" in preview and "  semantic/y.md → semantic:y " in preview
    assert _run(root, "--prune") == 0
    printed = capsys.readouterr()
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"] == ["x"]
    assert printed.err == "" and "skipped" not in printed.out
    counts = "1 written, 0 unchanged, 0 failed (0 flagged conflicted"
    assert f"1 rows from the bundle into acme/dst: {counts}" in printed.out
    assert ", 1 pruned" in printed.out
    assert [(key, row["value"]) for (_a, _s, key), row in loom.rows.items()] == [("y", "same fact")]


def test_conflicts_found_inline_and_by_the_judge_are_counted(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve = loom.post
    verdicts = {"a": "conflict", "c": "pending"}

    async def judged(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await serve(op, body)
        if op == "memory.set":
            out["conflict_verdict"] = verdicts.get(body["memory_key"], "clear")
        return out

    monkeypatch.setattr(loom, "post", judged)
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("c"), _entry("d")])) == 0
    out = capsys.readouterr().out
    assert "3 written" in out
    assert "1 flagged conflicted, 1 awaiting a conflict verdict" in out


def test_a_row_past_its_expiry_is_written_again_and_never_pruned(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_okf, "_now", lambda: _CLOCK)
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    for key in ("a", "gone"):
        loom.rows[("okf-sync", "-", key)]["expires_at"] = "2026-09-01T11:59:59"  # a second ago
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert loom.writes() == ["memory.set"]


def test_a_row_with_an_expiry_still_ahead_is_left_alone(
    tmp_path: Path, loom: _FakeLoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_okf, "_now", lambda: _CLOCK)
    root = _bundle(tmp_path / "b", [_entry("a")])
    assert _run(root) == 0
    loom.rows[("okf-sync", "-", "a")]["expires_at"] = "2026-09-01T12:00:01"  # a second ahead
    loom.calls.clear()
    assert _run(root) == 0
    assert loom.writes() == []


def test_tags_that_are_not_a_list_refuse_the_import_and_force_import_drops_them(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _bundle(tmp_path / "b", [_entry("a")])
    concept = root / "semantic" / "a.md"
    concept.write_text(concept.read_text().replace("tags:\n- lesson", "tags: 5"))
    assert _run(root) == 2
    assert loom.calls == []
    assert "`tags` is not a list" in capsys.readouterr().err

    assert _run(root, "--force-import") == 0  # read with no tags, not a traceback
    (written,) = [b for op, b in loom.calls if op == "memory.set"]
    assert all(t.startswith(("okf:", "origin:")) for t in written["tags"])  # the import's own


def test_prune_keeps_a_copy_someone_locked(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    loom.rows[("okf-sync", "-", "gone")]["lock_mode"] = "no_delete"
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert "memory.delete_version" not in loom.writes()
    assert "0 pruned (1 kept" in capsys.readouterr().out


def test_a_failed_verify_exits_1(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _entry("a", verification="human", verified_by="human:alice@example.com")
    post = loom.post

    async def verify_refused(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.verify":
            raise RuntimeError("memory.verify → HTTP 503")
        return await post(op, body)

    monkeypatch.setattr(loom, "post", verify_refused)
    assert _run(_bundle(tmp_path / "b", [entry]), "--verify") == 1
    assert "1 failed to re-attest" in capsys.readouterr().out


def test_a_copy_gone_before_the_delete_counts_as_kept(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    post = loom.post

    async def gone_before_the_delete(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.delete_version":
            loom.rows.pop(("okf-sync", "-", "gone"))
        return await post(op, body)

    monkeypatch.setattr(loom, "post", gone_before_the_delete)
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert "0 pruned (1 kept" in capsys.readouterr().out


def test_an_export_says_when_a_row_was_deleted_before_its_full_read(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("c")])) == 0
    post = loom.post

    async def deleted_before_the_full_read(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await post(op, body)
        if op == "memory.bulk_get":
            out["results"].pop("c", None)
        return out

    monkeypatch.setattr(loom, "post", deleted_before_the_full_read)
    capsys.readouterr()
    pointer = _export(tmp_path / "out")
    assert "complete" not in pointer and pointer["concepts"] == 1
    assert "not marked complete: a listed row was deleted before its full read" in (
        capsys.readouterr().out
    )


def test_the_prune_skip_notice_names_every_reason_a_bundle_is_unmarked() -> None:
    for reason in ("--limit", "--include-tombstoned", "read every row", "older release"):
        assert reason in cli_okf._PRUNE_SKIPPED


def test_prune_keeps_a_row_its_writer_rewrote_without_the_import_trace(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The same token writes the key again as an ordinary row after the import listed it:
    # prune's own read sees the new trace and keeps the row.
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")])) == 0
    post = loom.post

    async def rewritten_before_the_read(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if _prune_read(op, body) and body["memory_keys"] == ["gone"]:
            loom.put("okf-sync", "gone", source_trace="", tags=[], actor=_ACTOR)
        return await post(op, body)

    monkeypatch.setattr(loom, "post", rewritten_before_the_read)
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert ("okf-sync", "-", "gone") in loom.rows
    assert "memory.delete_version" not in loom.writes()
    assert "0 pruned (1 kept" in capsys.readouterr().out


def test_a_namespace_whose_last_exportable_row_turned_high_is_not_pruned(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    # The export holds the high row home and writes no concepts; prune refuses an empty
    # bundle, so the earlier public copy stays until it is deleted by hand.
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a")])) == 0
    files, _orphans, held = cli_okf._plan_export(
        [_entry("a", sensitivity="high")],
        [],
        [],
        [],
        namespace="src",
        title=None,
        include_high=False,
        complete=True,
        links_complete=True,
    )
    assert held == 1
    cli_okf._write_bundle(tmp_path / "2" / "b", files)
    capsys.readouterr()
    assert _run(tmp_path / "2" / "b", "--prune") == 2
    assert "the bundle has no concepts" in capsys.readouterr().err
    assert ("okf-sync", "-", "a") in loom.rows


def test_an_import_ends_with_the_notes_of_its_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import whose answers name a field the server did not apply and a part
    it could not read ends with its counts alone, counts a call twice or not at all (each
    answer the server gave is one call), or when the notes change standard output or the
    exit code."""
    edge = {"from_key": "a", "to_key": "b", "relation": "supports", "author": "x"}
    root = _bundle(tmp_path / "b", [_entry("a"), _entry("b")], edges=[edge])
    printed = []
    for keys in ({}, NOTED):
        answered = okf_client_over(monkeypatch, _FakeLoom(), keys)
        assert _run(root, "--server-url", "http://loom") == 0
        printed.append(capsys.readouterr())
    assert printed[0].err == "" and printed[1].out == printed[0].out
    assert len(answered) >= 2 and printed[1].err == run_notes_of(answered)


# ---- --prune and the links that left the bundle -----------------------------------

_MARK = okf.IMPORT_LINK_MARK
_AB = {"from_key": "a", "to_key": "b", "relation": "supports", "author": "x"}
_AC = {"from_key": "a", "to_key": "c", "relation": "supports", "author": "x"}
_A_GONE = {"from_key": "a", "to_key": "gone", "relation": "supports", "author": "x"}
# The last line's note on a link the prune left: one of its keys is no end.
_KEPT = "kept: an end is not in the bundle and was not pruned by this run"


def _retracted(loom: _FakeLoom) -> list[tuple[str, str, str]]:
    """The edges the import sent a tombstone for."""
    return [
        (body["from_key"], body["to_key"], body["relation"])
        for op, body in loom.calls
        if op == "memory.link" and body.get("tombstone")
    ]


def _abc() -> list[dict[str, Any]]:
    return [_entry("a"), _entry("b"), _entry("c")]


def test_prune_retracts_only_its_own_row_of_a_link_that_left_the_bundle(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a link the import wrote stays live after it left a complete bundle, or
    when the prune retracts a link still in the bundle, one someone made by hand, one
    between keys the bundle does not hold, or another author's row of the edge; or when
    a second run of the same bundle sends a tombstone again."""
    assert _run(_bundle(tmp_path / "1" / "b", _abc(), edges=[_AB, _AC])) == 0
    # Another author links the same edge, the import's token links two keys by hand, and
    # it holds a marked link between keys this bundle never held (another bundle's).
    loom.link("a", "b", "supports", author="bo", why="bo checked it")
    loom.link("b", "c", "refines", author=loom.author, why="made by hand")
    loom.link("x", "y", "supports", author=loom.author, why=f"{_MARK}semantic/x.md")
    kept = dict(loom.link_rows)
    loom.calls.clear()
    capsys.readouterr()

    root = _bundle(tmp_path / "2" / "b", _abc(), edges=[_AC])
    assert _run(root, "--prune") == 0

    assert _retracted(loom) == [("a", "b", "supports")]
    assert loom.writes() == ["memory.link"]
    del kept[("a", "b", "supports", loom.author)]
    assert loom.link_rows == kept
    # The edge is still served: the other author's row holds it.
    assert {"from_key": "a", "to_key": "b", "relation": "supports"} in loom.edges
    out = capsys.readouterr().out
    assert f"1 typed edges retracted (1 {_KEPT})" in out

    loom.calls.clear()
    assert _run(root, "--prune") == 0
    assert loom.writes() == []
    assert "0 typed edges retracted (1 kept" in capsys.readouterr().out


def test_a_link_whose_end_row_this_run_pruned_is_retracted(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the link of a row this run deletes outlives it: its key is no longer
    in the bundle, yet this run pruned its row."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")], edges=[_A_GONE])) == 0
    loom.calls.clear()
    assert _run(_bundle(tmp_path / "2" / "b", [_entry("a")]), "--prune") == 0
    assert [b["memory_key"] for op, b in loom.calls if op == "memory.delete_version"] == ["gone"]
    assert _retracted(loom) == [("a", "gone", "supports")]
    assert loom.link_rows == {}
    assert "1 pruned, 1 typed edges retracted" in capsys.readouterr().out


def test_a_bundle_whose_links_are_not_marked_complete_retracts_none_and_says_so(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a bundle that does not say it holds every typed link (an export with
    --no-links, one an older release wrote) drives a retraction, or when the last line
    does not say why none was made. Its rows are still pruned."""
    entries = [*_abc(), _entry("gone")]
    assert _run(_bundle(tmp_path / "1" / "b", entries, edges=[_AB])) == 0
    loom.calls.clear()
    capsys.readouterr()
    root = _bundle(tmp_path / "2" / "b", _abc(), links_complete=False)
    assert "links_complete" not in okf_lint.generation_pointer(okf_lint.read_bundle(root))
    assert _run(root, "--prune") == 0
    assert loom.writes() == ["memory.delete_version"]
    assert not any(body.get("own") for _, body in loom.calls)
    out = capsys.readouterr().out
    assert "1 pruned, no typed edge retracted: the export does not mark its typed links" in out


def test_prune_with_no_links_retracts_none(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when --no-links, which keeps the import off the target's links, still
    reads or retracts them under --prune."""
    assert _run(_bundle(tmp_path / "1" / "b", _abc(), edges=[_AB])) == 0
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", _abc()), "--prune", "--no-links") == 0
    assert loom.writes() == []
    assert "memory.export_evidence" not in [op for op, _ in loom.calls]
    assert capsys.readouterr().out.rstrip().endswith("0 pruned")


def test_prune_dry_run_lists_the_links_the_run_retracts_and_writes_nothing(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run writes, or lists other links than the run after it retracts:
    the link at a row the run would prune is one of them, though the dry run leaves the
    row in place."""
    entries = [*_abc(), _entry("gone")]
    assert _run(_bundle(tmp_path / "1" / "b", entries, edges=[_AB, _A_GONE])) == 0
    held = dict(loom.link_rows)
    loom.calls.clear()
    capsys.readouterr()
    root = _bundle(tmp_path / "2" / "b", _abc())
    assert _run(root, "--prune", "--dry-run") == 0
    assert loom.writes() == [] and loom.link_rows == held
    out = capsys.readouterr().out
    assert "  would delete gone\n" in out
    assert "  would retract a supports b\n  would retract a supports gone\n" in out
    assert "1 would be pruned, 2 typed edges would be retracted" in out

    assert _run(root, "--prune") == 0
    assert _retracted(loom) == [("a", "b", "supports"), ("a", "gone", "supports")]
    assert "1 pruned, 2 typed edges retracted" in capsys.readouterr().out


def test_two_bundles_with_disjoint_keys_never_retract_each_others_links(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a bundle retracts the link another bundle's import wrote with the same
    token between keys this bundle does not hold: both carry the same mark and the same
    author."""
    assert _run(_bundle(tmp_path / "a" / "kb", _abc(), edges=[_AB]), agent="sync-a") == 0
    loom.calls.clear()
    capsys.readouterr()
    root_b = _bundle(tmp_path / "b" / "kb", [_entry("from-b")])
    assert _run(root_b, "--prune", agent="sync-b") == 0
    assert _retracted(loom) == []
    assert ("a", "b", "supports", loom.author) in loom.link_rows
    assert f"0 typed edges retracted (1 {_KEPT})" in capsys.readouterr().out


def test_a_bundle_retracts_the_link_another_bundle_of_its_token_holds_between_shared_keys(
    tmp_path: Path, loom: _FakeLoom
) -> None:
    """The documented limit of two bundles imported with one token that both hold a
    link's two keys: the link is one row of that token, so the bundle without it retracts
    it and the bundle with it writes it again, on each run. Fails when the selection
    stops taking a key the bundle holds as an end."""
    with_link = _bundle(tmp_path / "b" / "kb", _abc(), edges=[_AB])
    without = _bundle(tmp_path / "a" / "kb", _abc())
    assert _run(with_link, "--prune", agent="sync-b") == 0
    for _cycle in range(2):
        loom.calls.clear()
        assert _run(without, "--prune", agent="sync-a") == 0
        assert _retracted(loom) == [("a", "b", "supports")]
        assert loom.link_rows == {}
        loom.calls.clear()
        assert _run(with_link, "--prune", agent="sync-b") == 0
        assert loom.writes() == ["memory.link"] and _retracted(loom) == []
        assert loom.link_rows == {("a", "b", "supports", loom.author): f"{_MARK}semantic/a.md"}


def test_a_copy_the_prune_kept_keeps_its_links(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row that left the bundle and stays, because someone locked it, loses
    the links the import wrote at it, in a dry run or a real one: the prune that keeps a
    copy keeps what hangs on it, and counts the link as kept."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")], edges=[_A_GONE])) == 0
    loom.rows[("okf-sync", "-", "gone")]["lock_mode"] = "no_delete"
    held = dict(loom.link_rows)
    root = _bundle(tmp_path / "2" / "b", [_entry("a")])
    for flags, would in ((("--prune", "--dry-run"), " would be"), (("--prune",), "")):
        loom.calls.clear()
        capsys.readouterr()
        assert _run(root, *flags) == 0
        assert loom.writes() == [] and loom.link_rows == held
        out = capsys.readouterr().out
        assert "would retract" not in out
        assert f"0{would} pruned (1 kept: written by another writer" in out
        assert f"0 typed edges{would} retracted (1 {_KEPT})" in out

    # Unlocked, the next run prunes the row and retracts its link.
    del loom.rows[("okf-sync", "-", "gone")]["lock_mode"]
    assert _run(root, "--prune") == 0
    assert _retracted(loom) == [("a", "gone", "supports")] and loom.link_rows == {}


@pytest.mark.parametrize(
    "stays",
    [{"lock_mode": "no_delete"}, {"source_trace": "conversation:t1", "actor": "human:bo"}],
    ids=["locked", "rewritten-by-another-writer"],
)
def test_a_key_pruned_in_one_session_and_kept_in_another_keeps_its_links(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str], stays: dict[str, str]
) -> None:
    """Fails when the prune of one session's copy of a key retracts the key's links
    while another copy of it outside the bundle stays in another session: one someone
    locked, or one another writer rewrote without the import's trace, which the prune
    does not consider at all. A dry run says the same as the run after it."""
    link = {"from_key": "a", "to_key": "k", "relation": "supports", "author": "x"}
    both = [_entry("k", session_id="s1"), _entry("k", session_id="s2", agent="writer-b")]
    first = _bundle(tmp_path / "1" / "b", [_entry("a"), *both], edges=[link])
    assert _run(first, "--keep-sessions") == 0
    loom.rows[("okf-sync", "s2", "k")].update(stays)
    root = _bundle(tmp_path / "2" / "b", [_entry("a")])
    for flags, would in ((("--dry-run",), " would be"), ((), "")):
        loom.calls.clear()
        capsys.readouterr()
        assert _run(root, "--keep-sessions", "--prune", *flags) == 0
        out = capsys.readouterr().out
        assert "would retract" not in out
        assert f"0 typed edges{would} retracted (1 {_KEPT})" in out
        assert ("a", "k", "supports", loom.author) in loom.link_rows
        assert ("okf-sync", "s2", "k") in loom.rows
    assert loom.writes() == ["memory.delete_version"]
    assert ("okf-sync", "s1", "k") not in loom.rows


def test_a_link_whose_end_an_earlier_run_pruned_without_retracting_stays(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """The documented limit of a run that prunes a row and cannot retract its link, here
    against a server that does not list a caller's own links: on a later run, against a
    server that does, the row's key is neither in the bundle nor pruned by that run, so
    the link stays and the last line counts it as kept. Fails when a later run takes a
    key outside both as an end."""
    assert _run(_bundle(tmp_path / "1" / "b", [_entry("a"), _entry("gone")], edges=[_A_GONE])) == 0
    root = _bundle(tmp_path / "2" / "b", [_entry("a")])
    loom.knows_own = False
    loom.calls.clear()
    capsys.readouterr()
    assert _run(root, "--prune") == 0
    assert loom.writes() == ["memory.delete_version"]
    out = capsys.readouterr().out
    assert "1 pruned, no typed edge retracted: the server does not list a caller's own" in out

    loom.knows_own = True
    for _later in range(2):
        loom.calls.clear()
        assert _run(root, "--prune") == 0
        assert loom.writes() == []
        assert ("a", "gone", "supports", loom.author) in loom.link_rows
        assert f"0 pruned, 0 typed edges retracted (1 {_KEPT})" in capsys.readouterr().out


def test_an_import_without_prune_retracts_no_link_and_reads_no_own_listing(
    tmp_path: Path, loom: _FakeLoom, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import that was not asked to prune retracts a link that left the
    bundle, or reads the caller's own links to look for one."""
    assert _run(_bundle(tmp_path / "1" / "b", _abc(), edges=[_AB])) == 0
    loom.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", _abc())) == 0
    assert loom.writes() == []
    assert not any(body.get("own") for _, body in loom.calls)
    assert ("a", "b", "supports", loom.author) in loom.link_rows
    assert "retracted" not in capsys.readouterr().out


def test_own_links_that_cannot_be_read_exit_1_and_retract_none(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a pruning import whose read of the caller's own links failed exits 0,
    or does not say on its last line why it retracted no link."""
    assert _run(_bundle(tmp_path / "1" / "b", _abc(), edges=[_AB])) == 0
    _failing(loom, monkeypatch, "memory.export_evidence")
    capsys.readouterr()
    # A bundle with no link reads the target's links once: the caller's own.
    assert _run(_bundle(tmp_path / "2" / "b", _abc()), "--prune") == 1
    printed = capsys.readouterr()
    assert "✗ cannot list this caller's links: memory.export_evidence → 503" in printed.err
    assert printed.out.rstrip().endswith(
        "0 pruned, no typed edge retracted: this caller's links could not be read"
    )
    assert ("a", "b", "supports", loom.author) in loom.link_rows


def test_a_server_that_does_not_know_own_retracts_none_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an import takes the links of a server a release behind, which ignores
    `own` and lists every author's, as the caller's own: the link listed here left the
    bundle and carries the import's mark, so a list taken as its own would retract it.
    The run ends with the field the server did not apply."""
    fake = _FakeLoom()
    okf_client_over(monkeypatch, fake, {})
    served = ("--server-url", "http://loom")
    assert _run(_bundle(tmp_path / "1" / "b", _abc(), edges=[_AB]), *served) == 0
    fake.knows_own = False
    fake.calls.clear()
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", _abc()), "--prune", *served) == 0
    assert fake.writes() == []
    assert [body.get("own") for op, body in fake.calls if op == "memory.export_evidence"] == [True]
    printed = capsys.readouterr()
    assert "no typed edge retracted: the server does not list a caller's own links" in printed.out
    assert printed.err == in_calls("not applied by the server: own", 1)


def test_a_failed_retraction_exits_1_and_is_counted(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(_bundle(tmp_path / "1" / "b", _abc(), edges=[_AB])) == 0
    _failing(loom, monkeypatch, "memory.link")
    capsys.readouterr()
    assert _run(_bundle(tmp_path / "2" / "b", _abc()), "--prune") == 1
    printed = capsys.readouterr()
    assert "0 typed edges retracted (1 failed)" in printed.out
    assert "✗ retract a supports b: memory.link → 503" in printed.err
    assert ("a", "b", "supports", loom.author) in loom.link_rows


def test_an_export_marks_its_links_complete_only_when_it_read_every_one(
    tmp_path: Path,
    loom: _FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an export that left typed links out, or could not tell it read them
    all, writes `loom.links_complete`: an import would then retract the links it missed.
    A bundle without it still says its rows are complete, and the export says why."""
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    assert _run(_bundle(tmp_path / "b", [_entry("a"), _entry("c")], edges=[_AC])) == 0
    capsys.readouterr()
    whole = _export(tmp_path / "whole", links=True)
    assert (whole["complete"], whole["links_complete"]) == (True, True)
    assert "not marked complete" not in capsys.readouterr().out

    unlinked = _export(tmp_path / "unlinked")  # --no-links
    assert unlinked["complete"] is True and "links_complete" not in unlinked
    assert "not marked complete" not in capsys.readouterr().out

    loom.edge_page = {"degraded": ["cursor_reset"]}
    partly = _export(tmp_path / "partly", links=True)
    assert partly["complete"] is True and "links_complete" not in partly
    assert "typed links not marked complete: the server answered a page" in capsys.readouterr().out

    loom.edge_page = {"has_more": True}  # more to read, and no cursor to read it with
    cut = _export(tmp_path / "cut", links=True)
    assert cut["complete"] is True and "links_complete" not in cut
    assert "ended before its last page; an import with --prune" in capsys.readouterr().out

    loom.edge_page = {}
    capped = _export(tmp_path / "capped", "--limit", "1", links=True)
    assert "complete" not in capped and "links_complete" not in capped
