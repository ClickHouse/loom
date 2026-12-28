"""A stand-in for the Loom that `loom export` and `loom import` talk to, and the bundles
their tests read: `FakeLoom`, the memory ops of one namespace, storing rows the way
memory.set does; `Deployment`, one per namespace with the namespace listings; `entry` and
`bundle`, a listed row and the bundle an export of such rows writes; `token`, `TOKEN` and
`ACTOR`, an unsigned token the CLI reads claims from and the actor it writes as; `refusal`,
what the CLI's client raises for a server's refusal."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.cli import okf as cli_okf
from server.core.errors import AuthInsufficientError, LoomServerError
from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemoryGetOutput, _MemoryListEntry
from server.memory.domain import okf_bundle as okf
from server.memory.domain.edge_relations import canonical_edge
from server.memory.domain.files import files_for_set
from server.memory.domain.graph_quality import canonical_entities
from server.memory.domain.procedural_contract import retype_for
from server.memory.domain.proposal_review import enforce_review
from server.memory.domain.record_kinds import carry_state
from server.memory.domain.review_policy import SET_ADVISORY
from server.memory.store import refusals
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check

NOW = datetime(2026, 9, 1, tzinfo=UTC)


def token(**claims: Any) -> str:
    """An unsigned token the CLI reads claims from."""
    body = {"sub": "okf-sync", "sa": True, "org": "token-org", **claims}
    return "e30." + base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=") + ".x"


# ACTOR is the actor these claims give.
TOKEN = token()
ACTOR = "process:okf-sync"


def entry(key: str, **over: Any) -> dict[str, Any]:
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


def bundle(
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
        exported_at=NOW,
        edges=edges,
        complete=complete,
        links_complete=links_complete,
    )
    cli_okf._write_bundle(root, files)
    return root


def refusal(op: str, status: int, error: LoomServerError) -> cli_okf._OpRefused:
    """What the client raises for the server's `error`, answered with `status`."""
    raw = json.dumps({"detail": error.to_detail()}).encode()
    return cli_okf._OpRefused(f"{op} → {cli_okf.error_line(status, '', raw)}", raw)


def _forgotten(op: str) -> cli_okf._OpRefused:
    """What the client raises for the server's refusal of a text deleted there."""
    return refusal(op, 422, refusals._refused())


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


class FakeLoom:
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
        self.actor = ACTOR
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
                    raise refusal(op, 403, e) from None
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

    async def __aenter__(self) -> FakeLoom:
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


class Deployment:
    """A fake Loom per namespace, and the namespace listings a caller of every namespace
    reads: the org's for an org admin, else its own, where list_mine also lists a
    namespace the token holds no role on (`unheld`): a member's claimed one (`jwt`), or
    for a token scoped per namespace or delegated, one its subject holds. `note` is a
    degraded note on the listing the caller reaches."""

    def __init__(
        self, *, caller: str = "admin", listing_refused: bool = False, note: str = ""
    ) -> None:
        self.by_namespace: dict[str, FakeLoom] = {}
        self.caller = caller
        self.listing_refused = listing_refused
        self.notes = [note] if note else []

    def __getitem__(self, namespace: str) -> FakeLoom:
        return self.by_namespace.setdefault(namespace, FakeLoom())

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

    async def __aenter__(self) -> Deployment:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass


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
