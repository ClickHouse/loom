"""The knowledge factory example on a scripted server: preflight, the stages, the result
document and the cleanup, with no store."""

from __future__ import annotations

import ast
import base64
import copy
import functools
import inspect
import json
import os
import re
import shutil
import sys
import tomllib
import uuid
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from server.core.naming import named
from server.memory.app.sensitivity_level import detect_level
from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import EXAMPLE, comparable, load_example

ROOT = EXAMPLE.parents[3]
GUIDE = ROOT / "docs/guides/knowledge-factory-workflow.md"
ORG, TEAM, OWN = "example-org", "kf-team-x", "kf-reporter-x"
REVIEWER, CURATOR, REPORTER = "kf-reviewer", "sa:kf-curator", "sa:kf-reporter"
RANK = {"viewer": 10, "writer": 20, "admin": 30}
READS = frozenset(
    {
        "ops.capabilities",
        "namespace.get",
        "grants.list",
        "namespace.list_mine",
        "memory.get",
        "memory.definitions.list",
        "memory.lineage",
        "knowledge.get",
        "knowledge.reports.get",
        "run.get",
        "run.reliance",
        "audit.list",
        "memory.search",
        "memory.proposals",
        "memory.provenance",
        "erasure.status",
        "erasure.list",
    }
)
# Ops the transport does not gate on the body's namespace: the handler decides.
UNGATED = frozenset(
    {
        "ops.capabilities",
        "namespace.list_mine",
        "namespace.register",
        "erasure.request",
        "erasure.status",
        "erasure.list",
    }
)
# Ops whose answer a model writes. The example calls none of them.
MODEL_WRITTEN = frozenset(
    {
        "assistant.ask",
        "code.ask",
        "memory.ask",
        "knowledge.synthesize",
        "knowledge.gaps.draft",
        "memory.consolidate",
        "tracker.answer",
    }
)


def token(
    subject: str,
    namespaces: list[str],
    roles: list[str],
    *,
    human: bool = False,
    ns_roles: dict[str, str] | None = None,
) -> str:
    """An unsigned token with the claims the SDK reads; `sa` is the scripted server's."""
    claims: dict[str, Any] = {"sub": subject, "org": ORG, "namespaces": namespaces, "roles": roles}
    claims.update(sa=not human, **({"ns_roles": ns_roles} if ns_roles else {}))
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.unsigned"


def tokens(**changed: str) -> dict[str, str]:
    made = {
        "reviewer": token(REVIEWER, [TEAM], ["admin"], human=True),
        "curator": token(CURATOR, [TEAM], ["writer"]),
        "reporter": token(REPORTER, [TEAM, OWN], ["writer"]),
    }
    return {**made, **changed}


def claims_of(request: httpx.Request) -> dict[str, Any]:
    payload = request.headers["authorization"].split(".")[1]
    return dict(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))


def refusal(code: str, **more: Any) -> dict[str, Any]:
    return {"detail": {"code": code, "message": code.lower(), **more}}


def not_routed() -> httpx.Response:
    """What a build answers for an op it does not serve."""
    return httpx.Response(404, json={"detail": "Not Found"})


def coded(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json=refusal(code))


def refused_for(reason: str) -> httpx.Response:
    """A refused resolution, as the server answers it: the reason is in the detail."""
    return httpx.Response(422, json=refusal("VALIDATION_FAILED", reason=reason))


def actor(who: dict[str, Any]) -> str:
    return ("process:" if who["sa"] else "human:") + str(who["sub"])


class ScriptedLoom:
    """Plays Loom for the ops the example calls. `script[(op, n)]` replaces the answer to
    the n-th call of `op` with a response or an error, or runs a function after it, whose
    response, when it returns one, is sent in place of the server's.
    `lag` serves one subject's reads of one op from the state before the last write.
    `wrong` names what this server gets wrong: an op whose role gate is off, or one of
    the behaviours of `FAULTS`. `served` holds the receipts: for each run that labelled a
    read, the versions of each key it was served, by content hash."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: dict[tuple[str, int], Any] = {}
        self.wrong: set[str] = set()
        self.lacks_ops: set[str] = set()
        self.lacks_fields: set[tuple[str, str]] = set()
        self.trace_log = False
        self.trace_late = 0
        self.served: dict[str, dict[str, dict[str, set[int]]]] = {}
        self.receipts_late = 0
        # The version of the shared copy each promotion wrote, in order.
        self.copies: list[int] = []
        # A promotion writes the copy, then its search document: this many searches of
        # the shared scope still read the search document of the promotion before.
        self.search_documents_late = 0
        self.erasure: dict[str, Any] = {"status": "completed", "residue_count": 0}
        tables = ("namespaces", "grants", "rows", "shared", "documents", "runs", "reports")
        self.state: dict[str, Any] = {name: {} for name in (*tables, "erasures")} | {"audit": []}
        self.before = copy.deepcopy(self.state)
        self.lagging: dict[tuple[str, str], list[Any]] = {}
        # Above 2^53 and not a double: a reader that holds it as a number rounds it.
        self.clock = 1796381474080645465
        self.issued = 0

    def lag(self, subject: str, op: str, reads: int) -> None:
        self.lagging[(subject, op)] = [self.before, reads]

    def ops(self, op: str, subject: str | None = None) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["op"] == op and subject in (None, c["subject"])]

    def new_id(self) -> str:
        self.issued += 1
        return str(uuid.UUID(int=self.issued))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not request.headers["authorization"].startswith("Bearer "):
            # The client sends the userinfo of a base URL in place of its token.
            return coded(401, "AUTH_INVALID")
        who = claims_of(request)
        if request.url.path == "/v1/whoami":
            names = {"subject": who["sub"], "org": who["org"], "is_service_account": who["sa"]}
            return httpx.Response(200, json={"authenticated": True, **names})
        op = request.url.path.removeprefix("/v1/")
        request_id = request.headers["x-request-id"]
        call = {"op": op, "subject": who["sub"], "body": json.loads(request.content)}
        call.update(run=request.headers.get("x-loom-run-id", ""), request_id=request_id)
        self.calls.append(call)
        scripted = self.script.get((op, len(self.ops(op))))
        if isinstance(scripted, Exception):
            raise scripted
        if isinstance(scripted, httpx.Response):
            return scripted
        status, body = self.answer(op, who, call)
        replaced = scripted(self) if callable(scripted) else None
        if isinstance(replaced, httpx.Response):
            return replaced
        return httpx.Response(status, json=body, headers={"X-Request-Id": request_id})

    def role(self, who: dict[str, Any], namespace: str) -> int:
        flat = namespace in who["namespaces"] and not who.get("ns_roles")
        held = max((RANK.get(role, 0) for role in who["roles"]), default=0) if flat else 0
        granted = self.state["grants"].get(namespace, {}).get(who["sub"], "")
        return max(held, RANK.get(granted, 0))

    def answer(self, op: str, who: dict[str, Any], call: dict[str, Any]) -> Any:
        handler = getattr(self, "on_" + op.replace(".", "_"), None)
        if op in self.lacks_ops or handler is None:
            return 404, {"detail": "Not Found"}
        needed = OPERATIONS_BY_NAME[op].required_role
        gated = op not in UNGATED and op not in self.wrong
        if gated and self.role(who, call["body"].get("namespace", "")) < needed:
            return 403, refusal("AUTH_INSUFFICIENT")
        lagging = self.lagging.get((who["sub"], op))
        if lagging and lagging[1] > 0:
            lagging[1] -= 1
            live, self.state = self.state, lagging[0]
            try:
                return handler(who, call["body"], call)
            finally:
                self.state = live
        if op not in READS:
            self.before = copy.deepcopy(self.state)
        return handler(who, call["body"], call)

    # ---- the registry ----------------------------------------------------------------

    def on_ops_capabilities(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        ops = []
        for name, op in OPERATIONS_BY_NAME.items():
            fields = [f for f in op.input_model.model_fields if (name, f) not in self.lacks_fields]
            if name not in self.lacks_ops:
                ops.append({"name": name, "request_fields": fields})
        return 200, {"ops": ops, "build_commit": "scripted", "schema_version": "1"}

    def on_namespace_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        found = self.state["namespaces"].get(body["namespace"])
        return 200, {"found": found is not None, **(found or {})}

    def on_grants_list(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        grants = self.state["grants"].get(body["namespace"], {})
        return 200, {"rows": [{"subject": s, "role": r} for s, r in grants.items()]}

    def on_namespace_list_mine(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        held = self.state["grants"].items()
        granted = {ns: by[who["sub"]] for ns, by in held if who["sub"] in by}
        rows = [{"namespace": ns, "role": role} for ns, role in granted.items()]
        rows += [{"namespace": ns, "role": "jwt"} for ns in who["namespaces"] if ns not in granted]
        return 200, {"rows": rows}

    def in_use(self, namespace: str) -> bool:
        """A name is in use once it is registered, holds a grant, or any earlier request
        named it: the server keeps a row for a read that ran over its latency budget,
        and here every request does."""
        named = [c for c in self.calls[:-1] if c["body"].get("namespace") == namespace]
        state = self.state
        return bool(namespace in state["namespaces"] or state["grants"].get(namespace) or named)

    def on_namespace_register(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        namespace = body["namespace"]
        if self.in_use(namespace) and self.role(who, namespace) < RANK["admin"]:
            return 403, refusal("AUTH_INSUFFICIENT")
        kept = {name: body[name] for name in ("tags", "kind", "owner_email", "description")}
        self.state["namespaces"][namespace] = kept
        self.state["grants"].setdefault(namespace, {})[who["sub"]] = "admin"
        return 200, {"namespace": namespace}

    # ---- memory ----------------------------------------------------------------------

    def row(self, body: Any, agent: str | None = None) -> Any:
        key = "|".join((body["namespace"], agent or body["agent"], body["memory_key"]))
        return self.state["rows"].get(key)

    def write(self, who: Any, body: Any, value: Any, **more: Any) -> dict[str, Any]:
        self.clock += 1001
        text = json.dumps(value, sort_keys=True).encode()
        row = {"memory_key": body["memory_key"], "value": value, "version": self.clock}
        row.update(content_sha256=sha256(text).hexdigest(), actor=actor(who), status="active")
        row.update({"memory_type": "semantic", "source_resource_id": "", "agent": body["agent"]})
        row.update(more)
        key = "|".join((body["namespace"], body["agent"], body["memory_key"]))
        self.state["rows"][key] = row
        return row

    def stale(self, what: str, held: str) -> tuple[int, Any] | None:
        """The 409 for a call that names a hash the row does not hold; None when this
        server accepts it. `held` is the hash the refusal names."""
        if what in self.wrong:
            return None
        named = "0" * 64 if what + " names another hash" in self.wrong else held
        return 409, refusal("PRECONDITION_FAILED", current_sha256=named)

    def on_memory_set(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        current, match = self.row(body), body.get("if_match_sha256")
        held = current["content_sha256"] if current else "absent"
        refused = self.stale("stale write", held if current else "") if match else None
        if refused and match != held:
            return refused
        proposed = body.get("proposed") and "proposals are active" not in self.wrong
        row = self.write(
            who,
            body,
            body["value"],
            status="proposed" if proposed else "active",
            memory_type=body.get("memory_type") or "semantic",
            source_resource_id=body.get("source_resource_id") or "",
        )
        return 200, {name: row[name] for name in ("memory_key", "content_sha256", "status")}

    def receipt(self, call: Any, row: dict[str, Any]) -> None:
        """Keep the revision of the stored row a read labelled with a run served. A
        lagging read leaves its receipt too, so receipts are no part of the state a lag
        replays."""
        if call["run"]:
            held = self.served.setdefault(call["run"], {}).setdefault(row["memory_key"], {})
            held.setdefault(row["content_sha256"], set()).add(row["version"])

    def on_memory_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        row = self.row(body)
        if row is None:
            return 200, {"found": False}
        self.receipt(call, row)
        # As the server answers: the row's fields, and not the key the request named.
        served = {name: value for name, value in row.items() if name != "memory_key"}
        return 200, {"found": True, **served, "version_text": str(row["version"])}

    def on_memory_promote(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        row = self.row(body)
        refused = self.stale("stale approval", row["content_sha256"])
        if refused and body["approved_sha256"] != row["content_sha256"]:
            return refused
        shared = {name: row[name] for name in ("memory_key", "value", "content_sha256")}
        shared.update(promoted_by=actor(who), rationale=body["rationale"], mechanism="review")
        shared.update(promotion_event=self.new_id(), namespace=body["namespace"])
        # A promotion writes a new copy, at a version of its own.
        self.clock += 1001
        self.copies.append(self.clock)
        shared["version"] = self.clock
        self.state["shared"][body["namespace"] + "|" + body["memory_key"]] = shared
        self.audited("memory.promote", who, call)
        return 200, {"promotion_event": shared["promotion_event"]}

    def governed(self, shared: dict[str, Any]) -> bool:
        """A definition is governed while its source row holds the approved text."""
        source = {"namespace": shared["namespace"], "memory_key": shared["memory_key"]}
        row = self.row(source, agent="-")
        return row is not None and row["content_sha256"] == shared["content_sha256"]

    def on_memory_definitions_list(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        listed = []
        for shared in self.state["shared"].values():
            if shared["namespace"] == body["namespace"]:
                governed = self.governed(shared) or "list stays governed" in self.wrong
                verdict = ("governed", "") if governed else ("lapsed", "changed")
                names = {"memory_key": shared["memory_key"], "verdict": verdict[0]}
                listed.append({**names, "lapse_reason": verdict[1]})
        return 200, {"definitions": listed}

    def on_memory_lineage(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        # A row that no promotion names answers with these fields empty.
        shared = self.state["shared"].get(body["namespace"] + "|" + body["memory_key"], {})
        names = ("promoted_by", "rationale", "promotion_event", "mechanism")
        return 200, {name: shared.get(name, "") for name in names}

    def on_memory_search(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        if body.get("scope") == "shared" and body.get("min_body_chars"):
            # A body floor turns the term leg off: the hit is the copy's search document,
            # which a promotion writes at the copy's version. Its text is the copy's, and
            # the answer holds its version as a number.
            late = self.search_documents_late > 0
            self.search_documents_late -= int(late)
            copies = self.state["shared"].values()
            hits = [
                {
                    "memory_key": shared["memory_key"],
                    "agent": "_shared",
                    "version": self.copies[-2] if late else shared["version"],
                    "content_excerpt": json.dumps(shared["value"]),
                }
                for shared in copies
                if shared["namespace"] == body["namespace"]
            ]
            return 200, {"results": hits, "term_leg": "off"}
        query = body["query"].lower()
        hits: list[dict[str, Any]] = []
        # The stored row each hit's text came from: a governed hit's is the shared copy.
        read: list[dict[str, Any]] = []
        for shared in self.state["shared"].values():
            names = [shared["value"]["term"], *shared["value"]["aliases"]]
            named = any(re.search(rf"\b{re.escape(name.lower())}\b", query) for name in names)
            governed = self.governed(shared) or "search stays governed" in self.wrong
            if shared["namespace"] == body["namespace"] and named and governed:
                text = json.dumps(shared["value"])
                hit = {"memory_key": shared["memory_key"], "governed": True, "agent": "_shared"}
                hits.append({**hit, "version": 0, "content_excerpt": text})
                source = {"namespace": shared["namespace"], "memory_key": shared["memory_key"]}
                misfiled = "a governed hit's receipt names the source row" in self.wrong
                read.append(self.row(source, agent="-") if misfiled else shared)
        served = {hit["memory_key"] for hit in hits}
        words = set(re.findall(r"[a-z]+", query))
        statuses = {"active", "proposed"} if "search serves proposals" in self.wrong else {"active"}
        hidden = set() if "search serves reflections" in self.wrong else {"reflection"}
        for key, row in self.state["rows"].items():
            text = json.dumps(row["value"])
            ordinary = row["status"] in statuses and row["memory_type"] not in hidden
            if not key.startswith(body["namespace"] + "|") or row["memory_key"] in served:
                continue
            if ordinary and words & set(re.findall(r"[a-z]+", text.lower())):
                hit = {"memory_key": row["memory_key"], "agent": row["agent"]}
                hits.append({**hit, "version": row["version"], "content_excerpt": text})
                read.append(row)
        for stored in read if "a search writes no receipt" not in self.wrong else []:
            self.receipt(call, stored)
        if call["run"] in self.state["runs"]:
            self.state["runs"][call["run"]]["searched"] += [hit["memory_key"] for hit in hits]
        leg = "timed_out" if "the term leg times out" in self.wrong else "complete"
        return 200, {"results": hits, "term_leg": leg}

    def on_memory_proposals(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        rows = self.state["rows"].items()
        listed = [r for k, r in rows if k.startswith(body["namespace"] + "|")]
        if "proposals are not listed" in self.wrong:
            listed = []
        return 200, {"proposals": [row for row in listed if row["status"] == "proposed"]}

    def on_memory_proposal_decide(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        accept = body["decision"] == "accept"
        if accept and who["sa"]:
            # A person accepts a proposal: the role alone does not admit a service account.
            return 403, refusal("AUTH_INSUFFICIENT")
        results = []
        for key, row in self.state["rows"].items():
            name = row["memory_key"]
            if not key.startswith(body["namespace"] + "|") or name not in body["memory_keys"]:
                continue
            # A decision names the hash of the text its reviewer read, and the reviewer
            # who accepts is not the proposer. A key it does not decide keeps its status.
            named = body.get("approved_sha256", {}).get(name) == row["content_sha256"]
            own = row["actor"] == actor(who) and "a proposer accepts" not in self.wrong
            decided = row["status"] == "proposed" and named and not (accept and own)
            if decided:
                row["status"] = "active" if accept else "rejected"
            reason = "" if decided else "refused"
            result = {"memory_key": name, "decided": decided, "status": row["status"]}
            results.append({**result, "reason": reason})
        self.audited("memory.proposal_decide", who, call)
        return 200, {"decided": sum(result["decided"] for result in results), "results": results}

    def on_memory_provenance(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        row = self.row(body)
        return 200, {"found": True, "source_resource_id": row["source_resource_id"]}

    def on_procedure_add(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        key = "procedure_" + re.sub(r"[^a-z0-9]+", "_", body["name"].lower()).strip("_")
        value = {name: body[name] for name in ("name", "situation", "steps")}
        self.write(who, {**body, "memory_key": key}, value, memory_type="procedural")
        return 200, {"memory_key": key}

    # ---- documents, runs, audit and erasure -------------------------------------------

    def on_knowledge_upsert(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        document = {"doc_id": self.new_id(), "revision": 1, "content": body["content"]}
        self.state["documents"][body["namespace"] + "|" + body["source_uri"]] = document
        return 200, {"doc_id": document["doc_id"]}

    def on_knowledge_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        found = self.state["documents"].get(body["namespace"] + "|" + body["source_uri"])
        return 200, {"found": found is not None, **(found or {})}

    # ---- reports -----------------------------------------------------------------------

    def cited(self, namespace: str, ref: str) -> bool:
        """Whether a reference names a run of the namespace or a reflection it holds."""
        kind, _, ident = ref.partition(":")
        if kind == "run":
            return self.state["runs"].get(ident, {}).get("namespace") == namespace
        rows = self.state["rows"].items()
        held = any(k.startswith(namespace + "|") and r["memory_key"] == ref for k, r in rows)
        return kind == "reflection" and held

    def on_knowledge_reports_submit(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        basis = [body[name] for name in ("namespace", "kind", "target_key", "problem")]
        if "a second submit files a second report" in self.wrong:
            basis.append(call["request_id"])
        report_id = sha256(json.dumps([who["sub"], *basis]).encode()).hexdigest()[:32]
        reports = self.state["reports"]
        if report_id not in reports:
            # A first filing names the row as `memory.get` serves it now, and references
            # its reporter reads.
            row = self.row({**body, "memory_key": body["target_key"]})
            if row is None:
                return 404, refusal("RESOURCE_NOT_FOUND")
            read = (int(body["target_version"]), body["target_sha256"])
            if read != (row["version"], row["content_sha256"]):
                return 409, refusal("PRECONDITION_FAILED")
            # The body's `run_id` is cited too, unless it names no run.
            run = named(body["run_id"])
            refs = [*body["evidence"], *([f"run:{run}"] if run else [])]
            if not all(self.cited(body["namespace"], ref) for ref in refs):
                return 422, refusal("VALIDATION_FAILED")
            report = {"report_id": report_id, "version": 1, "state": "open", "kind": body["kind"]}
            report.update({name: body[name] for name in ("namespace", "agent", "problem")})
            report.update(target_kind=body["target_kind"], target_key=body["target_key"])
            report.update(target_version=row["version"], evidence=list(body["evidence"]))
            report.update(reporter=who["sub"], assignee="", resolution_revision="")
            reports[report_id] = report
        held = reports[report_id]
        return 200, {name: held[name] for name in ("report_id", "state", "version")}

    def reported(self, report: dict[str, Any]) -> Any:
        """The row a report is about, as it is now."""
        key = {"namespace": report["namespace"], "memory_key": report["target_key"]}
        return self.row(key, agent=report["agent"])

    def unresolved(self, report: dict[str, Any], revision: str) -> str:
        """Why `revision` resolves no report, '' when it does. A resolution names the
        revision readers are served now, which is newer than the reported one and whose
        text the shared copy at its key holds."""
        row = self.reported(report)
        copy = self.state["shared"].get(report["namespace"] + "|" + report["target_key"])
        if row["version"] <= report["target_version"]:
            return "" if "a resolve needs no newer revision" in self.wrong else "not_newer"
        if int(revision) != row["version"]:
            return "not_served_revision"
        if copy is not None and copy["content_sha256"] != row["content_sha256"]:
            return "" if "a resolve needs no promotion" in self.wrong else "awaits_promotion"
        return ""

    def on_knowledge_reports_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        held = self.state["reports"].get(body["report_id"])
        if held is None or held["namespace"] != body["namespace"]:
            return 200, {"found": False}
        # A report is read by its reporter and by the namespace's administrators.
        if held["reporter"] != who["sub"] and self.role(who, body["namespace"]) < RANK["admin"]:
            return 200, {"found": False}
        row = self.reported(held)
        shown = {name: value for name, value in held.items() if name not in ("namespace", "agent")}
        shown["target_version_text"] = str(held["target_version"])
        shown["target_changed"] = row is None or row["version"] != held["target_version"]
        return 200, {"found": True, "report": shown}

    def on_knowledge_reports_update(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        held = self.state["reports"].get(body["report_id"])
        if held is None or held["namespace"] != body["namespace"]:
            return 404, refusal("RESOURCE_NOT_FOUND")
        if held["state"] == "resolved":
            return 422, refusal("VALIDATION_FAILED")
        if body["action"] == "resolve":
            why = self.unresolved(held, body["resolution_revision"])
            if why:
                if "a refused resolve resolves" in self.wrong:
                    held.update(state="resolved", version=held["version"] + 1)
                return 422, refusal("VALIDATION_FAILED", reason=why)
            held.update(state="resolved", resolution_revision=body["resolution_revision"])
        else:
            held.update(state="taken", assignee=who["sub"])
        held["version"] += 1
        self.audited("knowledge.reports.update", who, call)
        return 200, {name: held[name] for name in ("report_id", "state", "version")}

    def on_run_begin(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        run_id = uuid.UUID(self.new_id()).hex
        run = {"namespace": body["namespace"], "status": "active", "grade": "", "searched": []}
        self.state["runs"][run_id] = {**run, "grade_source": "", "memories_used": []}
        return 200, {"run_id": run_id}

    def on_run_complete(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        used = body.get("memories_used") or []
        self.state["runs"][body["run_id"]].update(status=body["status"], memories_used=used)
        if body.get("reflection"):
            key = {**body, "memory_key": "reflection:" + body["run_id"]}
            self.write(who, key, body["reflection"], memory_type="reflection")
        harm = len(used) if body["outcome"] == "negative" else 0
        applied = 0 if "no credit" in self.wrong else len(used)
        credit = {"used_applied": applied, "evidence_applied": 0, "harm_applied": harm}
        return 200, {**credit, "procedure_runs_recorded": 0}

    def on_run_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        run = self.state["runs"][body["run_id"]]
        # A trace row is written after its search answered: the first reads lack it.
        late = self.trace_log and self.trace_late > 0
        self.trace_late -= int(late)
        keys = list(dict.fromkeys(run["searched"])) if self.trace_log and not late else []
        recalled = len(keys) if self.trace_log else -1
        return 200, {"run": run, "recalled": recalled, "recalled_keys": keys}

    def on_run_reliance(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        run = self.state["runs"].get(body["run_id"])
        if run is None or run["namespace"] != body["namespace"]:
            return 200, {"found": False, "items": [], "truncated": False}
        # A receipt is written after its read answered: the first reads lack it.
        late = self.receipts_late > 0
        self.receipts_late -= int(late)
        served = {} if late else self.served.get(body["run_id"], {})
        reported = list(dict.fromkeys(run["memories_used"]))
        items = []
        # Reported keys first, in the order reported; one content is one revision under
        # every version it was read at, the highest version first; no hash in the answer.
        for key in [*reported, *(key for key in served if key not in reported)]:
            held = [sorted(versions) for versions in served.get(key, {}).values()]
            revisions = sorted(held, key=max, reverse=True)
            recorded = "reported" if held else "not_recorded"
            state = recorded if key in reported else "returned"
            item = {"kind": "memory", "key": key, "state": state}
            item["revisions"] = [{"versions": [str(v) for v in found]} for found in revisions]
            items.append(item)
        return 200, {"found": True, "items": items, "truncated": False}

    def on_run_grade(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        run = self.state["runs"][body["run_id"]]
        self.audited("run.grade", who, call)
        if run["status"] == "active":
            return 200, {"graded": 0, "skipped_active": 1}
        run.update(grade=body["grade"], grade_source=body["source"])
        return 200, {"graded": 1, "skipped_active": 0}

    def audited(self, event_type: str, who: Any, call: Any) -> None:
        row = {"namespace": call["body"]["namespace"], "event_type": event_type}
        self.state["audit"].append({**row, "request_id": call["request_id"], "actor": who["sub"]})

    def on_audit_list(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        scope = (body["namespace"], body["event_type"])
        rows = [r for r in self.state["audit"] if (r["namespace"], r["event_type"]) == scope]
        return 200, {"rows": rows}

    def on_erasure_request(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        namespace = body["scope_value"]
        if self.role(who, namespace) < RANK["admin"]:
            return 403, refusal("AUTH_INSUFFICIENT")
        for table in ("rows", "shared", "documents"):
            kept = self.state[table].items()
            self.state[table] = {k: v for k, v in kept if not k.startswith(namespace + "|")}
        for table in ("runs", "reports"):
            kept = self.state[table].items()
            self.state[table] = {k: v for k, v in kept if v["namespace"] != namespace}
        erasure_id = self.new_id()
        self.state["erasures"][erasure_id] = {"namespace": namespace, **self.erasure}
        return 200, {"erasure_id": erasure_id, **self.erasure}

    def on_erasure_status(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        erasure = self.state["erasures"].get(body["erasure_id"])
        if erasure is None:
            # As the server answers an id its ledger does not show: no status.
            return 200, {"found": False, "erasure_id": body["erasure_id"], "residue_count": 0}
        shown = {name: erasure[name] for name in ("status", "residue_count")}
        return 200, {"found": True, "erasure_id": body["erasure_id"], **shown}

    def on_erasure_list(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """The erasures of the namespaces the caller belongs to, newest first."""
        rows = []
        for erasure_id, erasure in reversed(self.state["erasures"].items()):
            if self.role(who, erasure["namespace"]):
                scope = {"scope_type": "namespace", "scope_value": erasure["namespace"]}
                shown = {name: erasure[name] for name in ("status", "residue_count")}
                rows.append({"erasure_id": erasure_id, **scope, **shown})
        return 200, {"rows": rows[: body["limit"]]}


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    example = load_example()
    monkeypatch.setattr(example, "VISIBILITY_POLL_S", 0)
    monkeypatch.setattr(example, "ERASURE_POLL_S", 0)
    return example


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> ScriptedLoom:
    loom = ScriptedLoom()
    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(loom))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    return loom


BASE = "http://example.invalid"


def arguments(path: Path, keys: dict[str, str] | None = None, base: str = BASE) -> list[str]:
    out = ["--result", str(path), "--base-url", base]
    for role, key in (tokens() if keys is None else keys).items():
        out += [f"--{role}-api-key", key]
    return out


def owners(**changed: str) -> dict[str, str]:
    """The two tokens `cleanup` takes: the reviewer's and the reporter's."""
    made = tokens(**changed)
    return {role: made[role] for role in ("reviewer", "reporter")}


def read(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text()))


async def run(
    kf: ModuleType, path: Path, keys: dict[str, str] | None = None, base: str = BASE
) -> tuple[int, dict[str, Any]]:
    """Run the example; return its exit code and the result file."""
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    code = await kf.main(["run", *arguments(path, keys, base), *names])
    return code, read(path)


async def cleanup(
    kf: ModuleType,
    path: Path,
    *,
    consent: bool = True,
    keys: dict[str, str] | None = None,
    base: str = BASE,
) -> int:
    flags = ["--accept-org-cache-loss"] if consent else []
    keys = owners() if keys is None else keys
    return int(await kf.main(["cleanup", *arguments(path, keys, base), *flags]))


def lost(loom: ScriptedLoom) -> None:
    """Scripted after a call: the server did what it asked and the answer did not arrive."""
    raise httpx.ReadError("the connection closed before the response")


def page(status: int = 200) -> httpx.Response:
    """An answer that is not the server's: a proxy's page."""
    return httpx.Response(status, text="<html>A proxy's page</html>")


def garbled(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after a call: the server did what it asked and a page came back."""
    return page()


def checks(result: dict[str, Any]) -> dict[str, bool]:
    return {check["name"]: check["passed"] for check in result["checks"]}


def stage(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(entry for entry in result["stages"] if entry["stage"] == name)


def misses(result: dict[str, Any]) -> set[tuple[str, str]]:
    return {(found["kind"], found["what"]) for found in stage(result, "preflight")["misses"]}


# ---- the passing run -------------------------------------------------------------------


async def test_the_result_equals_the_expected_document(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    printed = capsys.readouterr()
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())
    assert code == 0 and result["status"] == "passed"
    assert comparable(result) == expected["result"]
    assert json.loads(printed.out) == result
    first, *_, last = printed.err.splitlines()
    assert "checks Loom's contract" in first and "does not measure an agent" in first
    assert last == "10 of 16 coverage entries exercised; qualified: false"


async def test_coverage_has_one_source_and_qualified_follows_the_gating_entries(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    assert result["coverage"] == kf.COVERAGE and result["qualified"] is False
    staged = {entry["stage"] for entry in result["stages"]}
    checked = {check["stage"] for check in result["checks"]}
    for name, entry in kf.COVERAGE.items():
        if entry["kind"] == "stage":
            # Every stage runs, so its entry reads exercised and it holds checks.
            assert entry["exercised"] and name in staged and name in checked
        if not entry["exercised"]:
            assert entry["needs"]
    assert "control_unaffected_by_the_correction" in checks(result)

    # The example reads the revision each run was served from `run.reliance` and checks
    # it, so the entry is exercised and names no need.
    exercised = {"kind": "criterion", "exercised": True, "gates_qualified": True}
    assert kf.COVERAGE["revision_receipts"] == exercised
    assert {"run_1_revision_recorded", "run_2_revision_recorded"} <= set(checks(result))

    # `qualified` follows the gating entries and the status, and nothing else.
    for entry in result["coverage"].values():
        entry["exercised"] = entry["exercised"] or entry["gates_qualified"]
    assert kf.qualified(result) is True
    assert not result["coverage"]["real_agent_run"]["exercised"]
    assert kf.qualified({**result, "status": "failed"}) is False
    result["coverage"]["report"]["exercised"] = False
    assert kf.qualified(result) is False


async def test_every_called_op_is_registered_and_the_experimental_list_is_the_guides(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run(kf, tmp_path / "result.json")
    # The cleanup reads the ledger, its one other op, when a request gets no answer.
    server.script[("erasure.request", 1)] = lost
    await cleanup(kf, tmp_path / "result.json")
    called = {call["op"] for call in server.calls}
    assert called - {"ops.capabilities"} == set(kf.NEEDS)
    for op, fields in kf.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
    experimental = {op for op in kf.NEEDS if OPERATIONS_BY_NAME[op].maturity == "experimental"}
    line = next(ln for ln in GUIDE.read_text().splitlines() if "marked `experimental`" in ln)
    assert set(re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)`", line)) == experimental


def siblings() -> list[Path]:
    """The modules of the example beside the entry. A test that loops over none would
    pass without checking anything, so there is at least one."""
    found = sorted(EXAMPLE.parent.glob("knowledge_factory_*.py"))
    assert found
    return found


def test_the_example_imports_nothing_from_server() -> None:
    def imported(path: Path) -> set[str]:
        found = set()
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                found.add((node.module or "").split(".")[0])
        return found - set(sys.stdlib_module_names)

    assert imported(EXAMPLE) == {"loom"}
    # Neither the entry nor another module of the example: the entry runs as `__main__`,
    # so an import of it by name would run a second copy.
    for path in siblings():
        assert imported(path) <= {"loom"}, path.name


async def test_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(kf.NEEDS))
    searches = server.ops("memory.search")
    # Run 1's, the review window's, one per proposal, the accepted note's, run 2's, and
    # the reviewer's read of the copy each of its two promotions wrote.
    assert len(searches) == 8 and len(server.ops("memory.search", REVIEWER)) == 2
    for call in searches:
        body = call["body"]
        sent = {name: body[name] for name in kf.SEARCH}
        assert sent == kf.SEARCH and "memory_type" not in body
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["namespace_scope"], body["bodies"]) == ("this", "unit")
        # Only the read of a copy names the shared scope and turns the term leg off.
        leg_off = {"scope": "shared", "min_body_chars": 1} if call["subject"] == REVIEWER else {}
        assert {n: body[n] for n in ("scope", "min_body_chars") if n in body} == leg_off


async def test_every_call_stays_in_the_runs_org_and_its_two_namespaces(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    sessions = {f"kf-{result['run']['id']}-run-{number}" for number in (1, 2)}
    agents = {"-", *kf.AGENTS.values()}
    sent = [call for call in server.calls if call["op"] != "ops.capabilities"]
    for call in sent:
        body, op = call["body"], call["op"]
        # No row is one user's, and only a run's own two calls carry its session.
        assert (body["org"], body["user_id"]) == (ORG, "-"), op
        assert body["namespace"] in (TEAM, OWN), op
        in_a_run = op in ("run.begin", "run.complete")
        assert body["session_id"] in (sessions if in_a_run else {"-"}), op
        # One agent's rows or the namespace-wide ones; every agent's only for a search.
        assert body["agent"] in ({"*"} if op == "memory.search" else agents), op
    # Its owner aside, the reporter's namespace is named only by the curator's two
    # reads that the server must refuse.
    others = [c for c in sent if c["body"]["namespace"] == OWN and c["subject"] != REPORTER]
    assert [(c["op"], c["subject"]) for c in others] == [
        ("namespace.get", CURATOR),
        ("memory.get", CURATOR),
    ]

    # A run labels its two reads in the team namespace and nothing else.
    runs = {run["run_id"] for run in result["runs"].values()}
    labelled = [call for call in server.calls if call["run"]]
    assert {call["run"] for call in labelled} == runs
    read = sorted((c["op"], c["body"].get("memory_key", "")) for c in labelled)
    assert read == sorted([("memory.get", kf.PROCEDURE_KEY), ("memory.search", "")] * 2)
    assert all(call["body"]["namespace"] == TEAM for call in labelled)


async def test_the_problem_and_the_later_outcome_link_to_the_two_runs(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    # The expected document compares every link but for its ids.
    by_name = {link["name"]: link["ref"] for link in result["links"]}
    assert by_name["problem"]["run_id"] == result["runs"]["run_1"]["run_id"]
    assert by_name["later_outcome"]["run_id"] == result["runs"]["run_2"]["run_id"]


async def test_a_refusal_a_grade_and_the_window_search_carry_their_request_id(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    ids = {check["name"]: check["request_id"] for check in result["checks"]}
    # The reporter's second search is the review window's, and the reviewer's third
    # decision is the acceptance of its own proposal.
    decided = {
        "curator_promote_refused": server.ops("memory.promote", CURATOR)[0],
        "stale_write_refused_with_the_current_hash": server.ops("memory.set", CURATOR)[1],
        "stale_approval_refused_with_the_current_hash": server.ops("memory.promote", REVIEWER)[1],
        "window_no_hit_governed": server.ops("memory.search", REPORTER)[1],
        "reviewer_cannot_accept_its_own_proposal": server.ops(DECIDE, REVIEWER)[2],
        "run_1_graded_once": server.ops("run.grade")[0],
        "resolve_before_publication_refused": server.ops(UPDATE)[1],
        "resolve_of_unpromoted_correction_refused": server.ops(UPDATE)[2],
        "promotion_audited_to_the_reviewer": server.ops("memory.promote", REVIEWER)[2],
    }
    for name, call in decided.items():
        assert ids[name] == call["request_id"], name
    # A check that rests on more than one call names none.
    assert ids["proposal_not_served"] == ""


async def test_versions_survive_a_reader_that_holds_numbers_as_doubles(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    revisions = [entry["revision"] for entry in result["stages"] if "revision" in entry]
    revisions += [entry["copy"] for entry in result["stages"] if "copy" in entry]
    revisions += [run["control"]["revision"] for run in result["runs"].values()]
    revisions += [link["ref"] for link in result["links"] if "version" in link["ref"]]
    revisions.append(stage(result, "report")["handoff"]["target"])
    versions = [found["version"] for found in revisions if isinstance(found, dict)]
    by_name = {link["name"]: link["ref"] for link in result["links"]}
    versions.append(by_name["problem_to_correction"]["resolution_revision"])
    # The two a run was served are among them: `run.reliance` answers decimal text. So
    # are the two copies, whose version a search hit holds as a number, and the two a
    # report holds: the one it was filed against and the one that resolved it.
    assert len(versions) == 14 and all(isinstance(version, str) for version in versions)
    as_doubles = json.loads(json.dumps(result), parse_int=float)
    assert as_doubles["stages"] == result["stages"] and as_doubles["links"] == result["links"]
    # As a number, the same version would not survive the round trip.
    assert all(int(float(int(version))) != int(version) for version in versions)


# ---- preflight ---------------------------------------------------------------------------


async def test_preflight_names_every_miss_and_sends_no_write_op(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "fixture"
    shutil.copytree(kf.FIXTURE, fixture)
    (fixture / "numbers/week-2.json").unlink()
    (fixture / "procedure.json").write_text("{")
    monkeypatch.setattr(kf, "FIXTURE", fixture)
    server.lacks_ops.add("memory.lineage")
    server.lacks_fields.add(("memory.set", "if_match_sha256"))
    server.state["namespaces"][TEAM] = {"tags": []}
    server.state["grants"][OWN] = {CURATOR: "admin"}
    keys = tokens(curator=token(CURATOR, [TEAM], ["admin"]))

    code, result = await run(kf, tmp_path / "result.json", keys)

    assert misses(result) == {
        ("fixture", "numbers/week-2.json"),
        ("fixture", "procedure.json"),
        ("op", "memory.lineage"),
        ("field", "memory.set.if_match_sha256"),
        ("token", "curator"),
        ("namespace", TEAM),
        ("grant", OWN),
    }
    assert (code, result["status"]) == (4, "unavailable")
    assert {call["op"] for call in server.calls} == {
        "ops.capabilities",
        "namespace.get",
        "grants.list",
        "namespace.list_mine",
    }
    assert OWN not in {call["body"].get("namespace") for call in server.calls}
    assert [entry["status"] for entry in result["stages"][1:3]] == ["not_run", "not_run"]

    # Without its inputs the example sends nothing at all.
    server.calls.clear()
    code, result = await run(kf, tmp_path / "other.json", keys={})
    flags = {f"--{role}-api-key" for role in kf.ROLES}
    assert {what for kind, what in misses(result) if kind == "input"} == flags
    assert code == 3 and not server.calls


async def test_preflight_sends_no_refusal_probe_when_claims_fail(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    keys = tokens(curator=token(CURATOR, [TEAM, OWN], ["writer"]))
    code, result = await run(kf, tmp_path / "result.json", keys)
    assert code == 3 and misses(result) == {("token", "curator")}
    assert not server.ops("memory.definitions.list")
    assert OWN not in {call["body"].get("namespace") for call in server.calls}
    assert not server.state["namespaces"]


async def test_preflight_names_a_scoped_token(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    scoped = token(CURATOR, [TEAM], ["writer"], ns_roles={TEAM: "writer", "elsewhere": "admin"})
    code, result = await run(kf, tmp_path / "result.json", tokens(curator=scoped))
    found = [m for m in stage(result, "preflight")["misses"] if m["what"] == "curator"]
    assert code == 3 and len(found) == 1
    assert found[0]["kind"] == "token" and "scoped token" in found[0]["detail"]
    assert not server.ops("memory.definitions.list")


@pytest.mark.parametrize(
    "base",
    ["example.invalid", "localhost:7777", "ftp://example.invalid", " " + BASE, "http://[::1"],
    ids=["no scheme", "a host and a port", "another scheme", "a leading space", "no URL at all"],
)
async def test_a_base_url_the_client_does_not_take_is_a_named_input_miss(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, base: str
) -> None:
    code, result = await run(kf, tmp_path / "result.json", base=base)
    assert (code, result["status"]) == (3, "not_ready")
    [found] = stage(result, "preflight")["misses"]
    assert (found["kind"], found["what"]) == ("input", "--base-url")
    assert found["detail"] == "not an http or https URL with a host"
    assert not server.calls and stage(result, "setup")["status"] == "not_run"


async def test_a_refused_base_url_is_named_beside_an_unset_token(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json", owners(), base="example.invalid")
    assert misses(result) == {("input", "--base-url"), ("input", "--curator-api-key")}
    assert code == 3 and not server.calls


@pytest.mark.parametrize(
    "directory",
    [
        "absent",
        "a file",
        # Root writes to a directory whatever its mode.
        pytest.param("read only", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root")),
    ],
)
async def test_a_result_path_that_cannot_be_written_is_a_named_input_miss(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    directory: str,
) -> None:
    parent = tmp_path / "parent"
    if directory == "a file":
        parent.write_text("")
    if directory == "read only":
        parent.mkdir(mode=0o500)
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    # The run ends with its exit code and prints the result it could not write.
    code = await kf.main(["run", *arguments(parent / "result.json"), *names])
    result = json.loads(capsys.readouterr().out)
    [found] = stage(result, "preflight")["misses"]
    assert (found["kind"], found["what"]) == ("input", "--result")
    assert found["detail"] == "its directory does not exist or cannot be written"
    assert (code, result["status"]) == (3, "not_ready")
    assert not server.calls


@pytest.mark.parametrize(
    "answer,named,code,said",
    [
        (coded(503, "BACKEND_UNAVAILABLE"), ("token", "reviewer"), 3, "503 BACKEND_UNAVAILABLE"),
        (not_routed(), ("op", "ops.capabilities"), 4, "404"),
    ],
    ids=["refused", "not served"],
)
async def test_a_failed_capabilities_read_is_a_named_miss(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    answer: httpx.Response,
    named: tuple[str, str],
    code: int,
    said: str,
) -> None:
    # The first capabilities read is the reviewer's.
    server.script[("ops.capabilities", 1)] = answer
    exit_code, result = await run(kf, tmp_path / "result.json")
    assert exit_code == code and misses(result) == {named}
    found = stage(result, "preflight")["misses"][0]
    # The code is the server's own: an answer that carries none names its status alone.
    assert found["detail"] == f"ops.capabilities: {said}"
    assert stage(result, "setup")["status"] == "not_run"
    assert not server.ops("namespace.register")


async def test_not_ready_and_unavailable_have_their_own_exit_codes(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    assert (await run(kf, tmp_path / "passed.json"))[0] == 0
    # The names are spent: the same run again is the operator's to fix.
    code, result = await run(kf, tmp_path / "spent.json")
    assert (code, result["status"]) == (3, "not_ready")
    assert misses(result) == {("namespace", TEAM), ("grant", TEAM), ("grant", OWN)}
    server.lacks_ops.add("run.grade")
    code, result = await run(kf, tmp_path / "lacking.json")
    assert (code, result["status"]) == (4, "unavailable")
    with pytest.raises(SystemExit) as usage:
        await kf.main(["run"])
    assert usage.value.code == 2


CLASSIFIED: list[tuple[str, Callable[[ScriptedLoom], None], str, int]] = [
    ("the probe lacks an op", lambda s: s.lacks_ops.add("run.grade"), "unavailable", 4),
    (
        "the probe lacks a request field",
        lambda s: s.lacks_fields.add(("memory.promote", "approved_sha256")),
        "unavailable",
        4,
    ),
    ("404", lambda s: s.script.update({("run.begin", 1): not_routed()}), "unavailable", 4),
    (
        "503 SCHEMA_PENDING",
        lambda s: s.script.update({("run.begin", 1): coded(503, "SCHEMA_PENDING")}),
        "unavailable",
        4,
    ),
    (
        "404 RESOURCE_NOT_FOUND",
        lambda s: s.script.update({("run.begin", 1): coded(404, "RESOURCE_NOT_FOUND")}),
        "failed",
        1,
    ),
    (
        "503 OVERLOADED",
        lambda s: s.script.update({("run.begin", 1): coded(503, "OVERLOADED")}),
        "failed",
        1,
    ),
]


@pytest.mark.parametrize("seen,arrange,status,code", CLASSIFIED, ids=[row[0] for row in CLASSIFIED])
async def test_the_classification_table_one_case_per_row(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    seen: str,
    arrange: Callable[[ScriptedLoom], None],
    status: str,
    code: int,
) -> None:
    arrange(server)
    exit_code, result = await run(kf, tmp_path / "result.json")
    assert (exit_code, result["status"]) == (code, status)
    stopped = next(entry for entry in result["stages"] if entry["status"] == status)
    if stopped["stage"] == "run_1":
        # A refusal mid-run is reported with what the server answered.
        assert stopped["detail"] == f"run.begin as reporter: {seen}"
        assert stopped["request_id"] == server.ops("run.begin")[0]["request_id"]
    else:
        assert stopped["stage"] == "preflight" and not server.ops("namespace.register")
    assert result["qualified"] is False and len(server.ops("run.begin")) <= 1


async def test_an_op_missing_after_a_passing_probe_is_unavailable(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[("knowledge.upsert", 1)] = not_routed()
    code, result = await run(kf, tmp_path / "result.json")
    assert (code, result["status"]) == (4, "unavailable")
    assert stage(result, "preflight")["status"] == "passed"
    assert stage(result, "setup")["status"] == "unavailable"
    assert stage(result, "run_1")["status"] == "not_run" and not server.ops("run.begin")


# ---- the reporter, the evidence and the control question ----------------------------------


def test_the_reporter_is_a_function_of_what_was_served(kf: ModuleType) -> None:
    fixture, _ = kf.load_fixture()
    expected = fixture["expected.json"]["reports"]
    procedure = fixture["procedure.json"]
    preference = fixture["curation.json"]["personal_request"]
    first, amended = fixture["definition.json"], fixture["curation.json"]["amended"]
    week_1, week_2 = fixture["numbers/week-1.json"], fixture["numbers/week-2.json"]

    def report(definition: Any, numbers: Any) -> Any:
        return kf.weekly_report(definition, procedure, preference, numbers)

    # The definition decides the outcome, whatever the week.
    assert report(first, week_1)["report"] != expected["week-1"]
    assert report(first, week_2)["report"] == {**expected["week-2"], "active_rate": None}
    assert report(amended, week_1)["report"] == expected["week-1"]
    assert report(amended, week_2)["report"] == expected["week-2"]
    assert report(None, week_2) == {"status": "blocked", "report": None}
    served = ["definition", "procedure", "preference", "numbers"]
    assert list(inspect.signature(kf.weekly_report).parameters) == served


def test_run_2_takes_its_definition_only_from_the_governed_hit_function(kf: ModuleType) -> None:
    text = json.dumps({"term": "active account", "source_column": "active_accounts"})
    hit = {"memory_key": kf.DEFINITION_KEY, "content_excerpt": text}
    other = {"memory_key": kf.PROCEDURE_KEY, "content_excerpt": "{}", "governed": True}
    assert kf.governed_definition({"results": [{**hit, "governed": True}]}) == json.loads(text)
    assert kf.governed_definition({"results": [hit]}) is None
    assert kf.governed_definition({"results": [{**hit, "governed": "true"}]}) is None
    assert kf.governed_definition({"results": [other, {**hit, "governed": True}]}) is None
    assert kf.governed_definition({"results": []}) is None


async def test_run_2_takes_its_definition_only_from_the_governed_hit(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def ungoverned(loom: ScriptedLoom) -> None:
        # The corrected text stays readable as an ordinary row; no hit is governed.
        loom.state["shared"].clear()

    server.script[("run.begin", 2)] = ungoverned
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, "run_2")["served"]["governed"] is False
    assert result["runs"]["run_2"]["report"] is None
    amended = server.state["rows"][f"{TEAM}|-|{kf.DEFINITION_KEY}"]["value"]
    assert amended == kf.load_fixture()[0]["curation.json"]["amended"]


async def test_the_reflection_holds_no_correction_and_no_number(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run(kf, tmp_path / "result.json")
    first, second = (call["body"] for call in server.ops("run.complete"))
    reflection = first["reflection"]
    assert set(reflection) == {"what_failed", "evidence"}
    assert reflection["evidence"] == [kf.DEFINITION_KEY]
    said = " ".join(reflection["what_failed"])
    assert "active_accounts" not in said and "active_users" not in said
    assert not re.search(r"\d", said)
    assert "reflection" not in second
    for body in (first, second):
        assert (body["status"], body["outcome"]) == ("completed", "none")
        assert body["memories_used"] == [kf.DEFINITION_KEY, kf.PROCEDURE_KEY]
        assert "recalled_keys" not in body and "memories_delivered" not in body


async def test_returned_has_both_branches(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    run_row = {"grade": "pass", "grade_source": "fixture-grader", "memories_used": ["a", "b"]}
    grader = {"actor": REVIEWER, "held_by": "loom", "read": "audit.list"}
    absent = kf.evidence_of({"run": run_row, "recalled": -1, "recalled_keys": []}, grader)
    assert absent["returned"] == {"state": "not_recorded"}
    assert absent["client_reported"] == {"state": "reported", "keys": ["a", "b"]}
    assert absent["graded"]["grader"] == grader and absent["graded"]["source"] == "fixture-grader"
    empty = kf.evidence_of({"run": run_row, "recalled": 0, "recalled_keys": []}, "not_recorded")
    assert empty["returned"] == {"state": "recorded", "count": 0, "keys": []}
    assert empty["graded"]["grader"] == "not_recorded"
    bare = kf.evidence_of({"run": {"memories_used": []}, "recalled": 1, "recalled_keys": ["a"]}, {})
    assert bare["returned"] == {"state": "recorded", "count": 1, "keys": ["a"]}
    assert bare["client_reported"] == {"state": "none"} and bare["graded"] == {
        "state": "not_graded"
    }

    # A server whose `run.get` holds what Loom returned to a run: the labelled search, by key.
    server.trace_log = True
    code, result = await run(kf, tmp_path / "result.json")
    recorded = {"state": "recorded", "count": 2}
    assert code == 0
    for found in result["runs"].values():
        returned = found["returned"]
        assert {name: returned[name] for name in recorded} == recorded
        assert set(returned["keys"]) == {kf.DEFINITION_KEY, kf.PROCEDURE_KEY}
        assert found["client_reported"]["state"] == "reported"


async def test_the_evidence_read_waits_for_the_recorded_search(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    graded = {"run": {"grade": "pass"}}
    served = {"recalled": 1, "recalled_keys": [kf.DEFINITION_KEY]}
    assert kf.evidence_shown({**graded, "recalled": -1}, "pass") is True
    assert kf.evidence_shown({**graded, **served}, "pass") is True
    assert kf.evidence_shown({**graded, "recalled": 0, "recalled_keys": []}, "pass") is False
    # Another key alone is not the run's search for the definition.
    other = {"recalled": 1, "recalled_keys": [kf.PROCEDURE_KEY]}
    assert kf.evidence_shown({**graded, **other}, "pass") is False
    assert kf.evidence_shown({**graded, **served}, "fail") is False

    # The grader's reads of run 1 pass; the evidence reads then lack the trace twice.
    server.trace_log = True
    server.script[("run.grade", 2)] = lambda loom: setattr(loom, "trace_late", 2)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    assert all(found["returned"]["count"] == 2 for found in result["runs"].values())
    evidence = stage(result, "evidence")["request_ids"]
    reads = [c for c in server.ops("run.get", REPORTER) if c["request_id"] in evidence]
    assert len(reads) == 4


async def test_a_recorded_search_that_never_shows_fails_the_evidence_read(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # A server whose `run.get` holds what Loom returned to a run, and that never shows
    # either run's search.
    never_traced(server)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, "evidence")["status"] == "failed"
    passed = checks(result)
    assert not passed["run_1_evidence_read"] and not passed["run_2_evidence_read"]
    for found in result["runs"].values():
        # What the run reports is what the server answered: recorded, and empty.
        assert found["returned"] == {"state": "recorded", "count": 0, "keys": []}
        assert found["graded"]["state"] == "graded"
        assert found["client_reported"]["keys"] == [kf.DEFINITION_KEY, kf.PROCEDURE_KEY]
    evidence = stage(result, "evidence")["request_ids"]
    reads = [c for c in server.ops("run.get", REPORTER) if c["request_id"] in evidence]
    assert len(reads) == 2 * kf.VISIBILITY_READS


# ---- the revision each run was served ------------------------------------------------------


async def test_the_result_names_the_revision_each_run_was_served(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and len(server.copies) == 2
    first, second = (stage(result, name)["revision"] for name in ("run_1", "run_2"))
    # Each run names the copy its governed hit was served: the one the last promotion
    # before it wrote, which no `memory.get` of the source row answers.
    names = {"kind": "memory", "namespace": TEAM, "key": kf.DEFINITION_KEY}
    assert first == {**names, "version": str(server.copies[0]), "read": kf.SERVED_READ}
    assert second == {**names, "version": str(server.copies[1]), "read": kf.SERVED_READ}
    assert first["version"] != second["version"]
    rows = [stage(result, name)["revision"] for name in ("setup", "investigation", "publication")]
    assert not {first["version"], second["version"]} & {row["version"] for row in rows}
    # The stage of each promotion names the copy it wrote, as the reviewer's search of
    # the shared scope answered it, and each run was served that copy.
    written = [stage(result, name)["copy"] for name in ("setup", "publication")]
    assert written == [
        {**names, "version": found["version"], "read": kf.COPY_READ} for found in (first, second)
    ]
    passed = checks(result)
    assert passed["run_1_revision_recorded"] and passed["run_2_revision_recorded"]
    assert passed["run_1_served_the_published_copy"] and passed["run_2_served_the_published_copy"]
    # A copy is read by the reviewer, under no run: the read leaves no run a receipt.
    copies = server.ops("memory.search", REVIEWER)
    assert [call["run"] for call in copies] == ["", ""]
    assert copies[0]["request_id"] in stage(result, "setup")["request_ids"]
    assert copies[1]["request_id"] in stage(result, "publication")["request_ids"]

    # One read per run, the reporter's, once the run is closed and graded.
    reads = server.ops("run.reliance")
    runs = [result["runs"][name]["run_id"] for name in ("run_1", "run_2")]
    assert [(c["subject"], c["body"]["run_id"]) for c in reads] == [(REPORTER, run) for run in runs]
    for read in reads:
        grades = [
            c for c in server.ops("run.grade") if c["body"]["run_id"] == read["body"]["run_id"]
        ]
        assert server.calls.index(grades[0]) < server.calls.index(read)
    # Each item the report lists is printed with the versions it was served at.
    said = capsys.readouterr().err
    for name, found in (("run_1", first), ("run_2", second)):
        assert f"  {name}: reported memory {kf.DEFINITION_KEY}: {found['version']}\n" in said
        assert f"  {name}: reported memory {kf.PROCEDURE_KEY}: " in said


async def test_the_newest_copy_is_named_when_a_lagging_search_served_the_source_row(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # After the correction's promotion the reporter's replica lags for two searches, which
    # serve the amended source row as an ordinary hit: one content under two versions.
    server.script[("memory.promote", 5)] = lambda loom: loom.lag(REPORTER, "memory.search", 2)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    run_2 = result["runs"]["run_2"]["run_id"]
    [versions] = server.served[run_2][kf.DEFINITION_KEY].values()
    published = int(stage(result, "publication")["revision"]["version"])
    assert versions == {published, server.copies[1]}
    assert stage(result, "run_2")["revision"]["version"] == str(server.copies[1])


def source_row_alone(loom: ScriptedLoom) -> httpx.Response:
    """A report that lists the definition at its source row's version and nowhere else."""
    listed = [{"versions": [str(DEFINITION(loom)["version"])]}]
    item = {"kind": "memory", "key": "definition/active-account", "state": "reported"}
    body = {"found": True, "items": [{**item, "revisions": listed}], "truncated": False}
    return httpx.Response(200, json=body)


async def test_the_wait_for_the_copys_receipt_does_not_end_on_the_source_rows(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # After the correction's promotion the reporter's replica lags for one search, which
    # serves the amended source row as an ordinary hit. Receipts are written one at a
    # time: the first read of run 2's report lists that row's version alone.
    server.script[("memory.promote", 5)] = lambda loom: loom.lag(REPORTER, "memory.search", 1)
    server.script[("run.reliance", 2)] = source_row_alone
    code, result = await run(kf, tmp_path / "result.json")
    published = stage(result, "publication")["revision"]["version"]
    served = stage(result, "run_2")["revision"]["version"]
    assert published == str(DEFINITION(server)["version"]) != str(server.copies[1])
    assert code == 0 and served == str(server.copies[1])
    run_2 = result["runs"]["run_2"]["run_id"]
    assert len([c for c in server.ops("run.reliance") if c["body"]["run_id"] == run_2]) == 2


async def test_a_run_that_was_not_served_the_published_copy_fails(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # Run 2's report never lists the copy the correction's promotion wrote: it lists the
    # source row's version, which is above the version run 1 was served.
    for read in range(2, 2 + kf.VISIBILITY_READS):
        server.script[("run.reliance", read)] = source_row_alone
    code, result = await run(kf, tmp_path / "result.json")
    run_2 = stage(result, "run_2")
    assert code == 1 and run_2["status"] == "failed"
    assert int(run_2["revision"]["version"]) > int(stage(result, "run_1")["revision"]["version"])
    # The stage names what the report lists, and not the copy the reviewer read.
    assert run_2["revision"]["version"] == stage(result, "publication")["revision"]["version"]
    assert run_2["revision"]["version"] != stage(result, "publication")["copy"]["version"]
    failed = {c["name"]: c["detail"] for c in result["checks"] if not c["passed"]}
    assert failed == {"run_2_served_the_published_copy": "another version"}


async def test_a_copy_the_reviewer_never_reads_stops_the_stage(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # After the correction's promotion the reviewer's searches still serve the copy of
    # the first one: no version is taken from a copy that holds another text.
    lagging = kf.VISIBILITY_READS + 1
    server.script[("memory.promote", 5)] = lambda loom: loom.lag(REVIEWER, "memory.search", lagging)
    code, result = await run(kf, tmp_path / "result.json")
    publication = stage(result, "publication")
    assert code == 1 and publication["status"] == "failed"
    assert publication["detail"] == "not_visible_in_time: the shared copy as the reviewer reads it"
    assert "copy" not in publication and stage(result, "run_2")["status"] == "not_run"
    assert len(server.ops("memory.search", REVIEWER)) == 1 + kf.VISIBILITY_READS


def search_document_lags(loom: ScriptedLoom) -> None:
    """Scripted after a promotion: one search reads its copy and not its search document."""
    loom.search_documents_late = 1


async def test_a_copys_version_is_not_the_search_document_of_an_earlier_promotion(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The reviewer's first search after the correction's promotion reads the copy it
    # wrote and the search document of the first promotion: the amended text at the
    # first copy's version, which does not end the wait.
    server.script[("memory.promote", 5)] = search_document_lags
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and all(checks(result).values()), checks(result)
    assert server.search_documents_late == 0
    first, second = (stage(result, name)["copy"]["version"] for name in ("setup", "publication"))
    assert (first, second) == (str(server.copies[0]), str(server.copies[1]))
    assert len(server.ops("memory.search", REVIEWER)) == 3


def test_a_copys_version_is_read_only_from_a_stored_row_with_the_approved_text(
    kf: ModuleType,
) -> None:
    approved = {"term": "active account", "aliases": []}

    def served(**hit: Any) -> dict[str, Any]:
        text = json.dumps(hit.pop("value", approved))
        return {"results": [{"memory_key": kf.DEFINITION_KEY, "content_excerpt": text, **hit}]}

    # The version a hit holds as a number, as decimal text.
    version = 1796381474080645465
    assert kf.copy_version(served(version=version), approved) == str(version)
    # A governed hit carries no version, and neither does a hit that names none.
    assert kf.copy_version(served(version=0, governed=True), approved) == ""
    assert kf.copy_version(served(), approved) == ""
    # Another text is the copy of another promotion, and another key is another row.
    assert kf.copy_version(served(version=version, value={"term": "other"}), approved) == ""
    assert kf.copy_version(served(version=version, memory_key="note/a"), approved) == ""
    assert kf.copy_version({"results": []}, approved) == kf.copy_version({}, approved) == ""
    unread = {"memory_key": kf.DEFINITION_KEY, "content_excerpt": "not JSON", "version": version}
    assert kf.copy_version({"results": [unread]}, approved) == ""


async def test_a_missing_receipt_is_reported_not_guessed(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def listed(*revisions: list[str], kind: str = "memory", key: str = "a") -> dict[str, Any]:
        held = [{"versions": versions} for versions in revisions]
        return {"found": True, "items": [{"kind": kind, "key": key, "revisions": held}]}

    def named(got: dict[str, Any]) -> Any:
        found = kf.served_revision(got, TEAM, "a")
        return found if isinstance(found, str) else found["version"]

    # The newest version by its number, whatever the order and the length of the text.
    assert named(listed(["9", "10"], ["8"])) == "10" and named(listed(["8"], ["9", "10"])) == "10"
    # No run, no item, a report with no receipt, and a revision held by its hash alone.
    for got in ({"found": False, "items": []}, {"found": True}, listed(), listed([])):
        assert named(got) == "not_recorded"
    # Another key's revision and a document's under the same key are not the memory's.
    assert named(listed(["7"], key="b")) == named(listed(["7"], kind="document")) == "not_recorded"

    # A server that writes a receipt for a keyed read and none for a search: the report
    # lists the procedure's revision and names none for the definition.
    server.wrong.add("a search writes no receipt")
    code, result = await run(kf, tmp_path / "result.json")
    run_1 = stage(result, "run_1")
    assert code == 1 and (run_1["status"], run_1["revision"]) == ("failed", "not_recorded")
    failed = {c["name"]: c["detail"] for c in result["checks"] if not c["passed"]}
    recorded = ("run_1_revision_recorded", "run_1_served_the_published_copy")
    assert failed == dict.fromkeys(recorded, "not_recorded")
    # The read was repeated for the whole wait, and its last answer held a version of the
    # procedure, which the stage does not print in the definition's place.
    assert len(server.ops("run.reliance")) == kf.VISIBILITY_READS
    assert set(server.served[result["runs"]["run_1"]["run_id"]]) == {kf.PROCEDURE_KEY}
    stored = {str(row["version"]) for row in server.state["rows"].values()}
    known = stored | {str(version) for version in server.copies}
    assert server.copies and not known & set(re.findall(r"\d{10,}", json.dumps(run_1)))
    assert stage(result, "run_2")["status"] == "not_run"


async def test_the_reliance_read_waits_for_a_receipt_written_after_the_answer(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The first two reads of run 1's report come before its receipts are written.
    server.receipts_late = 2
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and stage(result, "run_1")["revision"]["version"] == str(server.copies[0])
    run_1 = result["runs"]["run_1"]["run_id"]
    assert len([c for c in server.ops("run.reliance") if c["body"]["run_id"] == run_1]) == 3


NUMBER = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?(?![\w-]|\.\d)")


def numbers_in(value: Any) -> set[str]:
    """The numbers in the strings and the JSON numbers of `value`, as whole tokens: the
    digits inside an id, a hash or a version are not one."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return set().union(*(numbers_in(item) for item in value))
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return set()
    return set(NUMBER.findall(str(value)))


async def test_no_request_holds_a_figure_of_the_numbers_source(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The numbers come from the numbers source on every run and are never saved as
    # knowledge: no request of a whole run holds a count or a rate of a report.
    fixture, _ = kf.load_fixture()
    weeks = [fixture[name] for name in kf.FIXTURE_FILES if name.startswith("numbers/")]
    reports = fixture["expected.json"]["reports"].values()
    figures = {str(count) for week in weeks for count in week.values()}
    figures |= {report["active_rate"].split()[0] for report in reports}
    assert figures == {"1200", "804", "1260", "819", "67.0", "65.0"}
    assert (await run(kf, tmp_path / "result.json"))[0] == 0
    assert not figures & numbers_in([call["body"] for call in server.calls])
    # A number that ends a sentence or starts a line is found, as is a JSON number.
    found = numbers_in({"goal": "A report for 1200.", "content": "Counts:\n804 groups", "n": 65.0})
    assert found == {"1200", "804", "65.0"}
    assert numbers_in(["a1200", "1200-b", "0000-1200", "1200.5", "1.2.3", True]) == {"1200.5"}


# ---- the report ----------------------------------------------------------------------------


async def test_the_report_names_the_revision_that_was_read(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["coverage"]["report"]["exercised"] is True
    filed = stage(result, "report")
    # The reporter reads the source row by key and files against that read: revision 1,
    # which run 1 failed on, with its version as decimal text and the hash the read
    # answered. A governed hit carries neither.
    reads = [
        (c["body"]["agent"], c["body"]["memory_key"])
        for c in server.ops("memory.get", REPORTER)
        if c["request_id"] in filed["request_ids"]
    ]
    assert reads == [("-", kf.DEFINITION_KEY)]
    assert filed["revision"]["read"] == "memory.get before the report"
    read = {name: filed["revision"][name] for name in ("version", "sha256")}
    assert read == {name: stage(result, "setup")["revision"][name] for name in read}
    first = server.ops(SUBMIT)[0]
    sent = first["body"]
    assert (first["subject"], sent["agent"], sent["kind"]) == (REPORTER, "-", "outdated")
    assert (sent["target_kind"], sent["target_key"]) == ("memory", kf.DEFINITION_KEY)
    assert (sent["target_version"], sent["target_sha256"]) == (read["version"], read["sha256"])
    # As a number, the version would not survive a reader that holds doubles.
    assert int(float(int(sent["target_version"]))) != int(sent["target_version"])
    # The evidence is two references, to the run that failed and to its reflection; the
    # problem is what the reporter saw, with no column name and no figure.
    run_1 = result["runs"]["run_1"]["run_id"]
    assert sent["evidence"] == [f"run:{run_1}", f"reflection:{run_1}"]
    # The run is named in the body as well: unset, the SDK sends "-", which names no run.
    assert sent["run_id"] == run_1 and first["run"] == ""
    reflection = server.ops("run.complete")[0]["body"]["reflection"]
    assert sent["problem"] == reflection["what_failed"][0]
    assert "active_accounts" not in sent["problem"] and "active_users" not in sent["problem"]
    assert not re.search(r"\d", sent["problem"]) and "suggested_correction" not in sent

    # The reviewer takes the report, reads it and hands the curator the target it names
    # and its id. The curator holds `writer`: it calls no report op and reads the row.
    stored = report(server)
    assert result["ids"]["report_id"] == stored["report_id"]
    names = {"kind": "memory", "namespace": TEAM, "key": kf.DEFINITION_KEY}
    handed = {"report_id": stored["report_id"], "target": {**names, "version": read["version"]}}
    assert filed["handoff"] == handed and stored["assignee"] == REVIEWER
    callers = {c["subject"] for c in server.calls if c["op"].startswith("knowledge.reports.")}
    assert callers == {REPORTER, REVIEWER}
    assert {c["subject"] for c in server.ops(UPDATE)} == {REVIEWER}
    assert checks(result)["curator_read_the_reported_revision"] is True

    # The report ends resolved with the revision the promotion published, which Loom
    # holds as the link from the problem to its correction.
    published = stage(result, "publication")["revision"]["version"]
    assert (stored["state"], stored["resolution_revision"]) == ("resolved", published)
    link = next(link for link in result["links"] if link["name"] == "problem_to_correction")
    ref = {"kind": "report", "report_id": stored["report_id"], "resolution_revision": published}
    assert (link["ref"], link["held_by"]) == (ref, "loom")
    last = server.ops("knowledge.reports.get")[-1]
    assert last["subject"] == REPORTER
    assert last["request_id"] in stage(result, "evidence")["request_ids"]


async def test_a_second_submit_returns_the_same_report(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    first, second = server.ops(SUBMIT)
    # The same request under another request id: the report's id alone makes the repeat
    # the same report.
    assert first["body"] == second["body"] and first["request_id"] != second["request_id"]
    assert first["subject"] == second["subject"] == REPORTER
    assert list(server.state["reports"]) == [result["ids"]["report_id"]]
    assert checks(result)["second_submit_returns_the_same_report"] is True
    exercised = {"kind": "criterion", "exercised": True, "gates_qualified": True}
    assert result["coverage"]["repeated_report"] == exercised
    # The repeat precedes the take, so its answer is the first one's.
    assert server.calls.index(second) < server.calls.index(server.ops(UPDATE)[0])


async def test_a_resolve_before_publication_is_refused(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    take, early, unpromoted, resolve = server.ops(UPDATE)
    sent = [c["body"]["action"] for c in (take, early, unpromoted, resolve)]
    assert sent == ["take", "resolve", "resolve", "resolve"]
    # The early resolution names the only revision there is, the reported one, before
    # the curator writes a candidate.
    filed = stage(result, "report")
    assert early["request_id"] in filed["request_ids"]
    assert early["body"]["resolution_revision"] == filed["revision"]["version"]
    assert server.calls.index(early) < server.calls.index(server.ops(SET, CURATOR)[0])
    refused = next(c for c in result["checks"] if c["name"] == "resolve_before_publication_refused")
    assert (refused["passed"], refused["detail"]) == (True, "422 VALIDATION_FAILED")
    # The refusal changed nothing: the report the reviewer then read was still taken.
    assert checks(result)["report_unchanged_by_the_refused_resolve"] is True
    # A resolution that names the amended revision before its promotion is refused too:
    # the shared copy still holds the text promoted before it.
    promoted = server.ops(PROMOTE, REVIEWER)[2]
    assert server.calls.index(unpromoted) < server.calls.index(promoted)
    assert unpromoted["request_id"] in stage(result, "publication")["request_ids"]
    assert unpromoted["body"]["resolution_revision"] not in (
        filed["revision"]["version"],
        "",
    )
    late = next(
        c for c in result["checks"] if c["name"] == "resolve_of_unpromoted_correction_refused"
    )
    assert (late["passed"], late["detail"]) == (True, "422 VALIDATION_FAILED")
    # The resolution follows the promotion of the amended text and names the revision
    # `memory.get` served after it.
    assert server.calls.index(promoted) < server.calls.index(resolve)
    published = stage(result, "publication")["revision"]["version"]
    assert resolve["body"]["resolution_revision"] == published != filed["revision"]["version"]
    assert resolve["request_id"] in stage(result, "publication")["request_ids"]
    assert checks(result)["report_resolved_with_the_published_revision"] is True


# ---- the reporter's namespace ------------------------------------------------------------


async def test_the_reporters_registration_is_the_first_request_that_names_its_namespace(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    named = [c for c in server.calls if c["body"].get("namespace") == OWN]
    assert (named[0]["op"], named[0]["subject"]) == ("namespace.register", REPORTER)
    # It precedes every write, the reviewer's registration included.
    writes = [c for c in server.calls if c["op"] not in READS]
    assert writes[0] is named[0] and writes[1]["body"]["namespace"] == TEAM
    assert server.state["grants"][OWN] == {REPORTER: "admin"}
    passed = checks(result)
    assert passed["reporter_holds_the_only_grant_on_its_namespace"] is True
    assert passed["curator_reporter_namespace_refused"] is True


async def test_a_reporter_namespace_that_holds_a_row_ends_not_ready_before_any_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # A row under the name that no preflight read shows: another subject's grant.
    server.state["grants"][OWN] = {"someone-else": "viewer"}
    path = tmp_path / "result.json"
    code, result = await run(kf, path)
    assert (code, result["status"]) == (3, "not_ready")
    assert stage(result, "preflight")["status"] == "passed"
    setup = stage(result, "setup")
    assert setup["status"] == "not_ready" and "choose a new suffix" in setup["detail"]
    assert setup["request_id"] == server.ops("namespace.register")[0]["request_id"]
    assert [c["op"] for c in server.calls if c["op"] not in READS] == ["namespace.register"]
    assert not server.state["namespaces"] and not server.state["rows"]

    # Nothing was written, so the cleanup sends nothing and the file may be replaced.
    sent = len(server.calls)
    assert await cleanup(kf, path) == 0 and len(server.calls) == sent
    del server.state["grants"][OWN]
    server.calls.clear()
    assert (await run(kf, path))[0] == 0


# ---- writes once, reads that wait ---------------------------------------------------------


async def test_writes_are_sent_once(kf: ModuleType, server: ScriptedLoom, tmp_path: Path) -> None:
    assert kf.OPTIONS["retry"] == {"max_attempts": 1}
    await run(kf, tmp_path / "result.json")
    once = {
        "namespace.register": 2,
        "knowledge.upsert": 1,
        "procedure.add": 1,
        "run.begin": 2,
        "run.complete": 2,
        "run.grade": 2,
        # The report and its repeat, which files nothing.
        SUBMIT: 2,
        # The take, the resolution refused before the correction, the one refused before
        # the correction's promotion, and the resolution.
        UPDATE: 4,
    }
    assert {op: len(server.ops(op)) for op in once} == once
    promoted = [c["body"]["approved_sha256"] for c in server.ops("memory.promote", REVIEWER)]
    assert len(promoted) == 3 and len(set(promoted)) == 3
    assert len({c["body"]["run_id"] for c in server.ops("run.complete")}) == 2
    # One decision per proposal and decider: the curator's refused rejection and the
    # reviewer's rejection of the personal request, the acceptance of the team note, and
    # the reviewer's refused acceptance and rejection of its own note.
    decisions = [(c["subject"], c["body"]["decision"]) for c in server.ops(DECIDE)]
    assert decisions == [
        (CURATOR, "reject"),
        (REVIEWER, "reject"),
        (REVIEWER, "accept"),
        (REVIEWER, "accept"),
        (REVIEWER, "reject"),
    ]
    assert [c["body"]["memory_keys"] for c in server.ops(DECIDE)[3:]] == [
        [kf.REVIEWER_NOTE_KEY],
        [kf.REVIEWER_NOTE_KEY],
    ]


async def test_a_refused_write_is_not_sent_again(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[("run.complete", 1)] = coded(503, "OVERLOADED")
    code, result = await run(kf, tmp_path / "result.json")
    assert (
        code == 1 and stage(result, "run_1")["detail"] == "run.complete as reporter: 503 OVERLOADED"
    )
    assert len(server.ops("run.complete")) == 1 and not server.ops("run.grade")


@pytest.mark.parametrize(
    "op,call,stopped,what",
    [
        ("memory.set", 1, "setup", "memory.set as reviewer"),
        ("run.complete", 1, "run_1", "run.complete as reporter"),
    ],
    ids=["the first definition", "the close of run 1"],
)
async def test_a_write_answered_by_a_page_is_not_accepted_and_not_sent_again(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    op: str,
    call: int,
    stopped: str,
    what: str,
) -> None:
    # The server wrote, and a 200 that is not its answer came back.
    server.script[(op, call)] = garbled
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, stopped)["status"] == "failed"
    assert stage(result, stopped)["detail"] == f"{what}: INVALID_RESPONSE"
    assert len(server.ops(op)) == call and not server.ops("run.grade")
    later = kf.STAGES[kf.STAGES.index(stopped) + 1 :]
    assert {stage(result, name)["status"] for name in later} <= {"not_run"}


async def test_the_grade_is_sent_once_after_the_run_closed(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The reviewer's first two reads of run 1 still show it active.
    server.script[("run.complete", 1)] = lambda loom: loom.lag(REVIEWER, "run.get", 2)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    run_1 = result["runs"]["run_1"]["run_id"]
    order = [c["op"] for c in server.calls if c["body"].get("run_id") == run_1]
    # The reliance read follows the grade, the report and its repeat name the graded
    # run, and the evidence stage reads the run last.
    closed = ["run.complete", "run.get", "run.get", "run.get", "run.grade"]
    assert order == [*closed, "run.reliance", SUBMIT, SUBMIT, "run.get"]
    assert len(server.ops("run.grade")) == 2 and checks(result)["run_1_graded_once"] is True
    graded = server.ops("run.grade")[0]["body"]
    assert (graded["grade"], graded["source"]) == ("fail", "fixture-grader")


async def test_a_positive_read_is_repeated_until_it_shows_the_write(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # After the second promotion the reporter's replica lags for two searches.
    server.script[("memory.promote", 5)] = lambda loom: loom.lag(REPORTER, "memory.search", 2)
    code, result = await run(kf, tmp_path / "result.json")
    served = stage(result, "run_2")["served"]
    assert code == 0 and served["governed"] and served["text_equals_approved"]
    run_2 = result["runs"]["run_2"]["run_id"]
    assert len([c for c in server.ops("memory.search") if c["run"] == run_2]) == 3


# Each read that a check needs to show an earlier write: the write, the call after which
# a replica without that write answers, who reads, and the op. The calls are counted per
# op. `namespace.register` 1 is the reporter's and 2 the reviewer's. `memory.set` 1 is
# revision 1, 2 the personal request, 3 the candidate and 5 the amendment.
# `memory.promote` 1 is the first publication, 3 the reporter's refused one and 5 the
# approval of the amended text. `memory.proposal_decide` 2 rejects and 3 accepts.
# `run.complete` 1 closes run 1 and `run.grade` 2 grades run 2. The two
# `knowledge.reports.get` reads have no row: Loom reads a report with sequential
# consistency, so the read shows the last acknowledged change without a wait.
REGISTER, SET = "namespace.register", "memory.set"
PROMOTE, DECIDE = "memory.promote", "memory.proposal_decide"
SUBMIT, UPDATE = "knowledge.reports.submit", "knowledge.reports.update"
LAGS: list[tuple[str, tuple[str, int], tuple[str, int], str, str]] = [
    ("own namespace", (REGISTER, 1), (REGISTER, 1), REPORTER, "namespace.get"),
    ("own grant", (REGISTER, 1), (REGISTER, 1), REPORTER, "grants.list"),
    ("team namespace", (REGISTER, 2), (REGISTER, 2), REVIEWER, "namespace.get"),
    ("revision 1", (SET, 1), (SET, 1), REVIEWER, "memory.get"),
    ("first verdict", (PROMOTE, 1), (PROMOTE, 1), REVIEWER, "memory.definitions.list"),
    ("first copy", (PROMOTE, 1), (PROMOTE, 1), REVIEWER, "memory.search"),
    ("personal request", (SET, 2), (SET, 2), REPORTER, "memory.get"),
    ("revision 1 before the report", (SET, 1), ("run.grade", 1), REPORTER, "memory.get"),
    ("candidate", (SET, 3), (SET, 3), CURATOR, "memory.get"),
    ("lapse", (SET, 3), (SET, 3), REVIEWER, "memory.definitions.list"),
    ("lapse after the refusals", (SET, 3), (PROMOTE, 3), REVIEWER, "memory.definitions.list"),
    ("rejection", (DECIDE, 2), (DECIDE, 2), REVIEWER, "memory.get"),
    ("first promotion after review", (PROMOTE, 1), (DECIDE, 3), REVIEWER, "memory.lineage"),
    ("amendment before the approval", (SET, 5), (DECIDE, 3), REVIEWER, "memory.get"),
    ("amendment after the promotion", (SET, 5), (PROMOTE, 5), REVIEWER, "memory.get"),
    ("second verdict", (PROMOTE, 5), (PROMOTE, 5), REVIEWER, "memory.definitions.list"),
    ("second lineage", (PROMOTE, 5), (PROMOTE, 5), REVIEWER, "memory.lineage"),
    ("second copy", (PROMOTE, 5), (PROMOTE, 5), REVIEWER, "memory.search"),
    ("reflection", ("run.complete", 1), ("run.grade", 2), REPORTER, "memory.get"),
    ("source of the correction", (SET, 3), ("run.grade", 2), REPORTER, "memory.provenance"),
]


@pytest.mark.parametrize(
    "written,since,subject,read", [row[1:] for row in LAGS], ids=[row[0] for row in LAGS]
)
async def test_a_read_that_must_show_a_write_is_repeated_until_it_does(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    written: tuple[str, int],
    since: tuple[str, int],
    subject: str,
    read: str,
) -> None:
    held: dict[str, Any] = {}

    def keep(loom: ScriptedLoom) -> None:
        held["before"] = loom.before

    def lag(loom: ScriptedLoom) -> None:
        if since == written:
            keep(loom)
        loom.lagging[(subject, read)] = [held["before"], 2]

    server.script[written] = keep
    server.script[since] = lag
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and all(checks(result).values()), checks(result)
    # Both answers without the write were served.
    assert server.lagging[(subject, read)][1] == 0


async def test_a_read_that_never_shows_the_write_is_not_visible_in_time(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lagging = kf.VISIBILITY_READS + 1
    server.script[("memory.promote", 5)] = lambda loom: loom.lag(REPORTER, "memory.search", lagging)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 1 and stage(result, "run_2")["status"] == "failed"
    failed = {c["name"]: c["detail"] for c in result["checks"] if not c["passed"]}
    assert failed == {
        "run_2_first_result_governed": "not_visible_in_time",
        "run_2_served_text_equals_approved": "not_visible_in_time",
        "run_2_grade_is_pass": "fail",
        # Every search served the source row, so the report lists that row's version.
        "run_2_served_the_published_copy": "another version",
        "control_unaffected_by_the_correction": "",
    }
    run_2 = result["runs"]["run_2"]
    searched = [c for c in server.ops("memory.search") if c["run"] == run_2["run_id"]]
    assert len(searched) == kf.VISIBILITY_READS and run_2["report"] is None
    assert "a read did not show the expected write" in capsys.readouterr().err


async def test_negative_checks_confirm_visibility_first(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The reporter's replica shows the candidate only on its third keyed read.
    server.script[("memory.set", 3)] = lambda loom: loom.lag(REPORTER, "memory.get", 2)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and checks(result)["window_no_hit_governed"] is True
    review = [c for c in server.calls if c["request_id"] in stage(result, "review")["request_ids"]]
    reads = [
        (c["op"], c["body"].get("memory_key", ""))
        for c in review
        if c["subject"] == REPORTER and c["op"] in ("memory.get", "memory.search")
    ]
    keyed, search = ("memory.get", kf.DEFINITION_KEY), ("memory.search", "")
    assert reads[:4] == [keyed, keyed, keyed, search]
    # Each proposal is read by key before the search that must not return it.
    assert reads[4:8] == [
        ("memory.get", kf.PERSONAL_KEY),
        search,
        ("memory.get", kf.NOTE_KEY),
        search,
    ]
    assert result["observations"]["candidate_readable_by_ordinary_read"] is True


async def test_a_proposal_the_reporter_never_reads_stops_the_review(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The sixth `memory.set` writes the personal request as a team proposal.
    lagging = kf.VISIBILITY_READS + 1
    server.script[(SET, 6)] = lambda loom: loom.lag(REPORTER, "memory.get", lagging)
    code, result = await run(kf, tmp_path / "result.json")
    review = stage(result, "review")
    assert code == 1 and review["status"] == "failed"
    assert review["detail"] == "not_visible_in_time: the proposal as the reporter reads it"
    # No search is judged before the read shows the proposal it must not return.
    assert "proposal_not_served" not in checks(result)


# How a promotion ends without an answer the client can use, whether the server
# published, and what the example then says of the call.
UNANSWERED: list[tuple[str, Callable[[], Any], bool, str]] = [
    ("lost after it published", lambda: lost, True, ""),
    ("never arrived", lambda: httpx.ReadError("the connection closed"), False, "NETWORK"),
    ("a page after it published", lambda: garbled, True, ""),
    ("a page and nothing published", page, False, "INVALID_RESPONSE"),
    ("a 503", lambda: coded(503, "BACKEND_UNAVAILABLE"), False, "503 BACKEND_UNAVAILABLE"),
]


@pytest.mark.parametrize(
    "ending,landed,said", [row[1:] for row in UNANSWERED], ids=[row[0] for row in UNANSWERED]
)
async def test_a_promote_without_a_usable_answer_is_settled_by_reads_and_never_resent(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ending: Callable[[], Any],
    landed: bool,
    said: str,
) -> None:
    # The fifth promotion is the reviewer's approval of the amended text.
    server.script[("memory.promote", 5)] = ending()
    code, result = await run(kf, tmp_path / "result.json")
    assert len(server.ops("memory.promote", REVIEWER)) == 3
    assert server.ops("memory.promote")[-1]["subject"] == REVIEWER
    publication = stage(result, "publication")
    if landed:
        assert code == 0 and publication["status"] == "passed"
        event = server.state["shared"][f"{TEAM}|{kf.DEFINITION_KEY}"]["promotion_event"]
        assert result["ids"]["promotion_events"][-1] == event
        assert checks(result)["promotion_audited_to_the_reviewer"] is True
        assert "memory.promote got no usable answer; the reads show it" in capsys.readouterr().err
    else:
        assert code == 1 and publication["status"] == "failed"
        assert publication["detail"] == f"memory.promote got no usable answer: {said}"
        assert stage(result, "run_2")["status"] == "not_run"


@pytest.mark.parametrize("promotion", [1, 5], ids=["the first publication", "the correction"])
async def test_a_lost_promote_response_is_recovered_when_the_lineage_lags(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, promotion: int
) -> None:
    def lost_to_a_lagging_reader(loom: ScriptedLoom) -> None:
        # The lineage alone names this promotion: the row held the approved hash before.
        loom.lag(REVIEWER, "memory.lineage", 2)
        lost(loom)

    server.script[("memory.promote", promotion)] = lost_to_a_lagging_reader
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and all(checks(result).values()), checks(result)
    assert len(server.ops("memory.promote", REVIEWER)) == 3
    events = result["ids"]["promotion_events"]
    assert all(events) and len(set(events)) == 2
    assert events[-1] == server.state["shared"][f"{TEAM}|{kf.DEFINITION_KEY}"]["promotion_event"]


# ---- a check fails when the server gets its property wrong ---------------------------------

Change = Callable[[ScriptedLoom], None]
Pick = Callable[[ScriptedLoom], dict[str, Any]]
CURATION = json.loads((EXAMPLE.parent / "knowledge_factory_fixture/curation.json").read_text())
# The term's definition with another text, naming the retired column.
OTHER = {**CURATION["amended"], "body": "Another text.", "source_column": "active_users"}


def shared(loom: ScriptedLoom) -> dict[str, Any]:
    """The one promoted definition."""
    return next(iter(loom.state["shared"].values()))


def report(loom: ScriptedLoom) -> dict[str, Any]:
    """The one report."""
    return next(iter(loom.state["reports"].values()))


def document(loom: ScriptedLoom) -> dict[str, Any]:
    return next(iter(loom.state["documents"].values()))


def row_of(memory_type: str) -> Pick:
    """The team namespace's one row of `memory_type`."""

    def pick(loom: ScriptedLoom) -> dict[str, Any]:
        rows = loom.state["rows"].items()
        mine = (row for key, row in rows if key.startswith(TEAM + "|"))
        return next(row for row in mine if row["memory_type"] == memory_type)

    return pick


def registered(namespace: str) -> Pick:
    return lambda loom: loom.state["namespaces"][namespace]


def edit(pick: Pick, **fields: Any) -> Change:
    """Set `fields` on the entry `pick` finds."""
    return lambda loom: pick(loom).update(fields)


def wrong(name: str) -> Change:
    return lambda loom: loom.wrong.add(name)


def after(op: str, call: int, change: Change) -> Change:
    """Run `change` once the server answered the n-th call of `op`."""
    return lambda loom: loom.script.update({(op, call): change})


def answers(op: str, call: int, **body: Any) -> Change:
    """Answer the n-th call of `op` with `body`, and do nothing for it."""
    return lambda loom: loom.script.update({(op, call): httpx.Response(200, json=body)})


def unpublish(loom: ScriptedLoom) -> None:
    loom.state["shared"].clear()


def grant_the_curator(loom: ScriptedLoom) -> None:
    loom.state["grants"][OWN][CURATOR] = "viewer"


def audited_to_another(loom: ScriptedLoom) -> None:
    loom.state["audit"][-1]["actor"] = CURATOR


def forget_reliance(loom: ScriptedLoom) -> None:
    for found in loom.state["runs"].values():
        found["memories_used"] = []


def drop_the_reflection(loom: ScriptedLoom) -> None:
    rows = loom.state["rows"].items()
    loom.state["rows"] = {key: row for key, row in rows if row["memory_type"] != "reflection"}


def never_traced(loom: ScriptedLoom) -> None:
    """Keep the trace log, and from the last grade on show no run's labelled search."""
    loom.trace_log = True
    loom.script[("run.grade", 2)] = lambda loom: setattr(loom, "trace_late", 10**6)


DEFINITION, PROCEDURE = row_of("definition"), row_of("procedural")
UNGRADED = {"graded": 0, "skipped_active": 1}

# What the server gets wrong, and the checks that must fail on it. The calls a row
# names by number: the first `namespace.register` is the reporter's; `memory.set` 1 is
# the first definition, 2 the personal request, 3 the candidate; `memory.promote` 4 is
# the stale approval and 5 the approval of the amended text; `memory.proposal_decide` 2
# is the reviewer's rejection and 3 its acceptance; `knowledge.reports.update` 2 and 3
# are the refused resolutions and 4 the resolution.
FAULTS: list[tuple[str, Change, set[str]]] = [
    (
        "a writer's read of the definitions list is admitted",
        wrong("memory.definitions.list"),
        {
            "curator_definitions_list_refused",
            "reporter_definitions_list_refused",
            "preflight_found_no_miss",
        },
    ),
    (
        "the reporter's registration keeps no marker",
        after("namespace.register", 1, edit(registered(OWN), tags=[])),
        {"reporter_namespace_registered_with_the_marker"},
    ),
    (
        "the curator holds a grant on the reporter's namespace",
        after("namespace.register", 1, grant_the_curator),
        {"reporter_holds_the_only_grant_on_its_namespace", "curator_reporter_namespace_refused"},
    ),
    (
        "the reviewer's registration keeps no marker",
        after("namespace.register", 2, edit(registered(TEAM), tags=[])),
        {"reviewer_namespace_registered_with_the_marker"},
    ),
    (
        "the first definition is stored with another text",
        after("memory.set", 1, edit(DEFINITION, value=OTHER)),
        {"definition_revision_1_written"},
    ),
    (
        "the first promotion publishes nothing",
        after("memory.promote", 1, unpublish),
        {"definition_revision_1_published"},
    ),
    (
        "the source document gets no id",
        answers("knowledge.upsert", 1, doc_id=""),
        {"source_document_published"},
    ),
    (
        "the procedure is stored under another key",
        answers("procedure.add", 1, memory_key="procedure_other"),
        {"procedure_added"},
    ),
    (
        "the personal request is not stored active",
        answers("memory.set", 2, status="proposed"),
        {"personal_request_written"},
    ),
    (
        "run 1 is served no governed hit",
        after("run.begin", 1, unpublish),
        {"run_1_first_result_governed", "run_1_served_text_equals_approved"},
    ),
    (
        "the term leg of run 1's search times out",
        wrong("the term leg times out"),
        {"run_1_term_leg_complete"},
    ),
    (
        "run 1 is served another text than the approved one",
        after("run.begin", 1, edit(shared, value=OTHER)),
        {"run_1_served_text_equals_approved"},
    ),
    ("run 1 is credited nothing", wrong("no credit"), {"run_1_credit_counts"}),
    (
        "run 1 is served the corrected text",
        after("run.begin", 1, edit(shared, value=CURATION["amended"])),
        {"run_1_grade_is_fail"},
    ),
    (
        "the grade of run 1 is not recorded",
        answers("run.grade", 1, **UNGRADED),
        {"run_1_graded_once"},
    ),
    (
        "the grade of run 1 is audited to another subject",
        after("run.grade", 1, audited_to_another),
        {"run_1_grader_is_the_reviewer"},
    ),
    (
        "run 1's search leaves no receipt",
        wrong("a search writes no receipt"),
        {"run_1_revision_recorded", "run_1_served_the_published_copy"},
    ),
    (
        "the receipt of run 1's governed hit names the source row",
        wrong("a governed hit's receipt names the source row"),
        {"run_1_served_the_published_copy"},
    ),
    (
        "the report is filed in another state",
        answers(SUBMIT, 1, report_id="0" * 32, state="taken", version=1),
        {"report_filed_open"},
    ),
    (
        "a second submit files a second report",
        wrong("a second submit files a second report"),
        {"second_submit_returns_the_same_report"},
    ),
    (
        "the reviewer's take leaves the report open",
        answers(UPDATE, 1, report_id="0" * 32, state="open", version=2),
        {"report_taken_by_the_reviewer"},
    ),
    (
        "a resolution is accepted while the target holds no newer revision",
        wrong("a resolve needs no newer revision"),
        {"resolve_before_publication_refused"},
    ),
    (
        "the early resolution is refused with another reason",
        lambda loom: loom.script.update({(UPDATE, 2): refused_for("target_gone")}),
        {"resolve_before_publication_refused"},
    ),
    (
        "a resolve before the promotion is accepted",
        wrong("a resolve needs no promotion"),
        {"resolve_of_unpromoted_correction_refused"},
    ),
    (
        "the report holds another revision than the one its reporter read",
        after(SUBMIT, 1, edit(report, target_version=1)),
        {"report_names_the_revision_that_was_read"},
    ),
    (
        "the report holds no evidence",
        after(SUBMIT, 1, edit(report, evidence=[])),
        {"report_names_the_revision_that_was_read"},
    ),
    (
        "a refused resolution resolves the report",
        wrong("a refused resolve resolves"),
        {"report_unchanged_by_the_refused_resolve"},
    ),
    (
        "the definition changes between the report and the curator's read",
        after("knowledge.reports.get", 1, edit(DEFINITION, version=1)),
        {"curator_read_the_reported_revision"},
    ),
    (
        "the source document holds another text",
        after("knowledge.upsert", 1, edit(document, content="Another text.")),
        {"source_document_supports_the_correction"},
    ),
    (
        "the candidate is stored with another text",
        after("memory.set", 3, edit(DEFINITION, value=OTHER)),
        {"candidate_written"},
    ),
    (
        "the candidate is stored without its source",
        after("memory.set", 3, edit(DEFINITION, source_resource_id="")),
        {"candidate_names_its_source_and_author"},
    ),
    (
        "a write against a superseded hash is accepted",
        wrong("stale write"),
        {"stale_write_refused_with_the_current_hash"},
    ),
    (
        "a refused stale write names another hash",
        wrong("stale write names another hash"),
        {"stale_write_refused_with_the_current_hash"},
    ),
    (
        "the list keeps a changed definition governed",
        wrong("list stays governed"),
        {"window_definition_lapsed_changed"},
    ),
    (
        "a search serves a changed definition as governed",
        wrong("search stays governed"),
        {"window_no_hit_governed", "window_reporter_blocked"},
    ),
    (
        "the term leg of the search during review times out",
        after("memory.set", 3, wrong("the term leg times out")),
        {"window_term_leg_complete"},
    ),
    (
        "a search serves a run's reflection",
        wrong("search serves reflections"),
        {"window_hits_are_the_definition_or_the_procedure"},
    ),
    (
        "a writer's promotion is admitted",
        wrong("memory.promote"),
        {
            "curator_promote_refused",
            "reporter_promote_refused",
            "definitions_list_unchanged_by_refused_promotions",
            "published_definition_unchanged_by_the_review_checks",
        },
    ),
    (
        "an approval of a superseded hash is accepted",
        wrong("stale approval"),
        {"stale_approval_refused_with_the_current_hash"},
    ),
    (
        "a refused stale approval names another hash",
        wrong("stale approval names another hash"),
        {"stale_approval_refused_with_the_current_hash"},
    ),
    (
        "a writer reads another namespace by key",
        wrong("memory.get"),
        {"curator_read_of_reporter_namespace_refused"},
    ),
    (
        "a proposal is stored active",
        wrong("proposals are active"),
        {"proposal_recorded_as_proposed"},
    ),
    ("the proposals are not listed", wrong("proposals are not listed"), {"proposal_listed"}),
    (
        "a search serves a proposal",
        wrong("search serves proposals"),
        {"proposal_not_served", "team_note_not_served_while_proposed"},
    ),
    (
        "a writer's decision on a proposal is admitted",
        wrong("memory.proposal_decide"),
        {"curator_proposal_decide_refused"},
    ),
    (
        "the reviewer's rejection decides nothing",
        answers("memory.proposal_decide", 2, decided=0),
        {"proposal_rejected_by_the_reviewer"},
    ),
    (
        "the reviewer's acceptance decides nothing",
        answers("memory.proposal_decide", 3, decided=0),
        {"team_note_served_once_accepted"},
    ),
    (
        "a proposer's acceptance of its own proposal is decided",
        wrong("a proposer accepts"),
        {"reviewer_cannot_accept_its_own_proposal"},
    ),
    (
        "the row the reviewer reads holds another text",
        after("memory.promote", 4, edit(DEFINITION, value=OTHER)),
        {"reviewer_read_the_amended_text"},
    ),
    (
        "the promotion rewrites the row",
        after("memory.promote", 5, edit(DEFINITION, content_sha256="0" * 64)),
        {"published_hash_is_the_amended_hash"},
    ),
    (
        "the promotion makes the approver the author",
        after("memory.promote", 5, edit(DEFINITION, actor=f"human:{REVIEWER}")),
        {"author_is_the_curator"},
    ),
    (
        "the promotion leaves the definition lapsed",
        after("memory.promote", 5, edit(shared, content_sha256="0" * 64)),
        {"definition_governed_after_publication"},
    ),
    (
        "the lineage names a process as the approver",
        after("memory.promote", 5, edit(shared, promoted_by=f"process:{REVIEWER}")),
        {"promoted_by_is_the_human_reviewer"},
    ),
    (
        "the lineage names another promotion",
        after("memory.promote", 5, edit(shared, promotion_event="another")),
        {"lineage_names_this_promotion"},
    ),
    (
        "the lineage holds another rationale",
        after("memory.promote", 5, edit(shared, rationale="Another rationale.")),
        {"rationale_names_run_1"},
    ),
    (
        "the promotion is audited to another subject",
        after("memory.promote", 5, audited_to_another),
        {"promotion_audited_to_the_reviewer"},
    ),
    (
        "the resolution leaves the report taken",
        answers(UPDATE, 4, report_id="0" * 32, state="taken", version=3),
        {"report_resolved_with_the_published_revision"},
    ),
    (
        "run 2 is served no governed hit",
        after("run.begin", 2, unpublish),
        {"run_2_first_result_governed"},
    ),
    (
        "the term leg of run 2's search times out",
        after("run.begin", 2, wrong("the term leg times out")),
        {"run_2_term_leg_complete"},
    ),
    (
        "run 2 is served another text than the approved one",
        after("run.begin", 2, edit(shared, value=OTHER)),
        {"run_2_served_text_equals_approved", "run_2_grade_is_pass"},
    ),
    (
        "run 2 is credited nothing",
        after("run.begin", 2, wrong("no credit")),
        {"run_2_credit_counts"},
    ),
    (
        "the grade of run 2 is not recorded",
        answers("run.grade", 2, **UNGRADED),
        {"run_2_graded_once"},
    ),
    (
        "the grade of run 2 is audited to another subject",
        after("run.grade", 2, audited_to_another),
        {"run_2_grader_is_the_reviewer"},
    ),
    (
        "run 2's search leaves no receipt",
        after("run.begin", 2, wrong("a search writes no receipt")),
        {"run_2_revision_recorded", "run_2_served_the_published_copy"},
    ),
    (
        "the receipt of run 2's governed hit names the source row",
        after("run.begin", 2, wrong("a governed hit's receipt names the source row")),
        {"run_2_served_the_published_copy"},
    ),
    (
        "the procedure changes between the two runs",
        after("memory.promote", 5, edit(PROCEDURE, content_sha256="0" * 64)),
        {"control_unaffected_by_the_correction"},
    ),
    (
        "run.get loses what the client reported",
        after("run.grade", 2, forget_reliance),
        {"run_1_evidence_read", "run_2_evidence_read"},
    ),
    (
        "the trace log never shows a run's labelled search",
        never_traced,
        {"run_1_evidence_read", "run_2_evidence_read"},
    ),
    (
        # Dropped once the report that cites it is filed: a report whose reflection is
        # gone is refused, which stops the run before the evidence stage reads it.
        "the reflection of run 1 is not kept",
        after(SUBMIT, 2, drop_the_reflection),
        {"problem_recorded_by_the_reporter"},
    ),
    (
        "the published row loses its source",
        after("memory.promote", 5, edit(DEFINITION, source_resource_id="")),
        {"correction_names_the_source_document"},
    ),
    (
        "the resolved report names another revision than the published one",
        after(UPDATE, 4, edit(report, resolution_revision="1")),
        {"report_names_the_published_revision"},
    ),
]


@pytest.mark.parametrize("fault,arrange,named", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    fault: str,
    arrange: Change,
    named: set[str],
) -> None:
    arrange(server)
    code, result = await run(kf, tmp_path / "result.json")
    failed = {name for name, passed in checks(result).items() if not passed}
    assert named <= failed, fault
    stages = {check["stage"] for check in result["checks"] if check["name"] in named}
    # A miss of preflight is the operator's to fix; a check that fails later fails the run.
    ended = ("not_ready", 3) if stages == {"preflight"} else ("failed", 1)
    assert [(stage(result, name)["status"], code) for name in stages] == [ended]


def test_every_check_of_the_expected_result_has_a_fault(kf: ModuleType) -> None:
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())
    checked = {check["name"] for check in expected["result"]["checks"]}
    assert set().union(*(named for _, _, named in FAULTS)) == checked


# A 403 without Loom's code, as a proxy answers: the call, the stage that stops on it, the
# exit code, what the stage says, and the checks that fail with their details. The
# refusal check on the call, where one is made, names the status alone.
NOT_LOOMS: list[tuple[str, tuple[str, int], str, int, str, dict[str, str]]] = [
    (
        "a preflight probe",
        ("memory.definitions.list", 1),
        "preflight",
        3,
        "the operator's setup is not ready",
        {"curator_definitions_list_refused": "403", "preflight_found_no_miss": "1 miss(es)"},
    ),
    (
        "the reporter's registration",
        (REGISTER, 1),
        "setup",
        1,
        "namespace.register as reporter: 403",
        {},
    ),
    (
        "the curator's decision",
        (DECIDE, 1),
        "review",
        1,
        "failed checks: curator_proposal_decide_refused",
        {"curator_proposal_decide_refused": "403"},
    ),
]


@pytest.mark.parametrize(
    "call,stopped,code,said,failed",
    [row[1:] for row in NOT_LOOMS],
    ids=[row[0] for row in NOT_LOOMS],
)
async def test_a_403_that_is_not_looms_is_no_role_refusal(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    call: tuple[str, int],
    stopped: str,
    code: int,
    said: str,
    failed: dict[str, str],
) -> None:
    server.script[call] = page(403)
    exit_code, result = await run(kf, tmp_path / "result.json")
    assert (exit_code, stage(result, stopped)["detail"]) == (code, said)
    assert {c["name"]: c["detail"] for c in result["checks"] if not c["passed"]} == failed
    later = kf.STAGES[kf.STAGES.index(stopped) + 1 :]
    assert {stage(result, name)["status"] for name in later} <= {"not_run"}


async def test_a_probe_miss_calls_admitted_only_a_call_that_was_not_refused(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The role gate is off for the curator's probe, and a proxy refuses the reporter's.
    server.wrong.add("memory.definitions.list")
    server.script[("memory.definitions.list", 2)] = page(403)
    code, result = await run(kf, tmp_path / "result.json")
    said = {found["what"]: found["detail"] for found in stage(result, "preflight")["misses"]}
    answered = "memory.definitions.list answered {}, not Loom's 403"
    admitted = "; the admitted call may have registered the namespace"
    assert code == 3 and said == {
        "curator": answered.format(200) + admitted,
        "reporter": answered.format(403),
    }


# ---- cleanup -----------------------------------------------------------------------------


async def test_a_second_cleanup_sends_no_erasure(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    assert await cleanup(kf, path) == 0
    first = read(path)
    assert first["cleanup"] == "completed" and len(first["erasures"]) == 2
    assert [c["subject"] for c in server.ops("erasure.request")] == [REVIEWER, REPORTER]
    assert [c["body"]["scope_value"] for c in server.ops("erasure.request")] == [TEAM, OWN]
    assert not [key for key in server.state["rows"] if key.startswith((TEAM, OWN))]
    assert len(first["remains"]) == 5 and TEAM in first["remains"][0]
    assert "replay cache" in capsys.readouterr().err

    # A later pass reads the two recorded erasures and asks for none.
    assert await cleanup(kf, path) == 0
    second = read(path)
    assert len(server.ops("erasure.request")) == 2
    assert second["erasures"] == first["erasures"] and second["cleanup"] == "completed"
    # The cleanup keeps the run's own record.
    assert second["status"] == "passed" and second["checks"] == first["checks"]


STOPS = [
    "preflight",
    "setup",
    "run_1",
    "report",
    "investigation",
    "review",
    "publication",
    "run_2",
    "evidence",
]


@pytest.mark.parametrize("stopped", STOPS)
async def test_cleanup_after_a_stop_at_each_stage(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stopped: str,
) -> None:
    assert list(kf.STAGES) == STOPS

    async def stop(self: Any) -> None:
        raise kf.Stop("failed", "stopped by the test")

    monkeypatch.setattr(kf.Factory, stopped, stop)
    path = tmp_path / "result.json"
    code, result = await run(kf, path)
    assert code == 1 and stage(result, stopped)["detail"] == "stopped by the test"
    sent = len(server.calls)

    assert await cleanup(kf, path) == 0
    record = read(path)
    # Setup registers the namespaces: a stop before it leaves nothing to erase, and a
    # run that did not pass preflight is cleaned without a request.
    registered = stopped not in ("preflight", "setup")
    assert record["cleanup"] == "completed"
    if stopped == "preflight":
        assert len(server.calls) == sent
    assert len(server.ops("erasure.request")) == (2 if registered else 0)
    assert len(record["erasures"]) == (2 if registered else 0)
    assert bool(record["remains"]) == registered
    assert not server.state["rows"] and not server.state["runs"]


async def test_cleanup_after_a_stop_between_the_two_registrations(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The reporter registers first; the reviewer's registration is the second.
    server.script[("namespace.register", 2)] = coded(503, "BACKEND_UNAVAILABLE")
    path = tmp_path / "result.json"
    code, _ = await run(kf, path)
    assert code == 1 and set(server.state["namespaces"]) == {OWN}
    assert await cleanup(kf, path) == 0
    erased = [c["body"]["scope_value"] for c in server.ops("erasure.request")]
    assert erased == [OWN]
    assert f"{TEAM}: absent, nothing to erase" in capsys.readouterr().err


async def test_cleanup_refuses_another_runs_result_file(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    _, result = await run(kf, path)
    other = tmp_path / "other.json"
    result["run"]["marker"] = "kf-example-run:another"
    other.write_text(json.dumps(result))
    rows = len(server.state["rows"])
    assert await cleanup(kf, other) == 3
    assert not server.ops("erasure.request") and len(server.state["rows"]) == rows
    assert "does not carry the marker kf-example-run:another" in capsys.readouterr().err
    assert read(other)["cleanup"] == "not_run"


async def test_cleanup_refuses_without_result_consent_or_marker(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    sent = len(server.calls)
    with pytest.raises(SystemExit) as usage:
        await kf.main(["cleanup", "--accept-org-cache-loss"])
    assert usage.value.code == 2
    # It acts with the two tokens that hold admin: it has no flag for the curator's.
    with pytest.raises(SystemExit) as usage:
        await cleanup(kf, path, keys=tokens())
    assert usage.value.code == 2
    assert await cleanup(kf, path, consent=False) == 3
    garbage = tmp_path / "garbage.json"
    garbage.write_text('{"run": {"marker": 1}}')
    assert await cleanup(kf, garbage) == 3
    assert await cleanup(kf, tmp_path / "absent.json") == 3
    assert len(server.calls) == sent

    server.state["namespaces"][OWN]["tags"] = ["someone-else"]
    assert await cleanup(kf, path) == 3
    assert not server.ops("erasure.request")
    assert read(path)["cleanup"] == "not_run"


@pytest.mark.parametrize(
    "ended",
    [
        {"status": "in_progress", "residue_count": 0},
        {"status": "failed", "residue_count": 0},
        {"status": "completed", "residue_count": 3},
    ],
    ids=["timeout", "failed", "residue"],
)
async def test_cleanup_timeout_or_residue_ends_failed_with_the_erasure_id(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ended: dict[str, Any],
) -> None:
    monkeypatch.setattr(kf, "ERASURE_READS", 3)
    path = tmp_path / "result.json"
    await run(kf, path)
    server.erasure = ended
    assert await cleanup(kf, path) == 1
    record = read(path)
    assert record["cleanup"] == "failed"
    assert [e["erasure_id"] for e in record["erasures"]] == list(server.state["erasures"])
    assert all(e["status"] == ended["status"] for e in record["erasures"])
    reads = 3 if ended["status"] == "in_progress" else 1
    assert len(server.ops("erasure.status")) == 2 * reads

    # Once the erasures have ended well, a later cleanup reads that and erases nothing.
    for erasure in server.state["erasures"].values():
        erasure.update(status="completed", residue_count=0)
    assert await cleanup(kf, path) == 0
    assert len(server.ops("erasure.request")) == 2
    assert read(path)["cleanup"] == "completed"


async def test_a_refused_status_read_keeps_the_recorded_erasures(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    assert await cleanup(kf, path) == 0
    first = read(path)
    # The tokens of the second pass no longer verify: its first status read is refused.
    server.script[("erasure.status", 3)] = coded(401, "AUTH_INVALID")
    assert await cleanup(kf, path) == 1
    failed = read(path)
    assert failed["cleanup"] == "failed"
    assert (failed["erasures"], failed["remains"]) == (first["erasures"], first["remains"])
    # A later pass reads the same two erasures and asks for none.
    assert await cleanup(kf, path) == 0
    assert read(path)["cleanup"] == "completed" and len(server.ops("erasure.request")) == 2


async def test_an_erasure_id_is_recorded_before_its_status_is_read(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    server.script[("erasure.status", 1)] = coded(503, "BACKEND_UNAVAILABLE")
    assert await cleanup(kf, path) == 1
    record = read(path)
    assert record["cleanup"] == "failed"
    assert [e["namespace"] for e in record["erasures"]] == [TEAM]
    assert [e["erasure_id"] for e in record["erasures"]] == list(server.state["erasures"])
    # The next pass reads that erasure and asks only for the one not yet requested.
    assert await cleanup(kf, path) == 0
    assert [c["body"]["scope_value"] for c in server.ops("erasure.request")] == [TEAM, OWN]
    assert [e["status"] for e in read(path)["erasures"]] == ["completed", "completed"]


def erased(loom: ScriptedLoom) -> list[str]:
    """The namespace of each `erasure.request` the server received, in order."""
    return [call["body"]["scope_value"] for call in loom.ops("erasure.request")]


@pytest.mark.parametrize(
    "ending,said",
    [(lost, "NETWORK"), (garbled, "INVALID_RESPONSE")],
    ids=["no response", "a page"],
)
async def test_an_erasure_whose_request_got_no_usable_answer_is_read_from_the_ledger(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ending: Callable[[ScriptedLoom], Any],
    said: str,
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    # The server erased the team namespace, and its answer did not arrive.
    server.script[("erasure.request", 1)] = ending
    assert await cleanup(kf, path) == 0
    record = read(path)
    assert record["cleanup"] == "completed"
    assert [e["erasure_id"] for e in record["erasures"]] == list(server.state["erasures"])
    assert [e["status"] for e in record["erasures"]] == ["completed", "completed"]
    assert f"{TEAM}: erasure.request got no usable answer: {said}" in capsys.readouterr().err
    # One request per namespace, and one ledger read for the unanswered one.
    assert erased(server) == [TEAM, OWN]
    assert [call["subject"] for call in server.ops("erasure.list")] == [REVIEWER]
    assert await cleanup(kf, path) == 0
    assert erased(server) == [TEAM, OWN] and read(path)["erasures"] == record["erasures"]


@pytest.mark.parametrize(
    "unanswered",
    [httpx.ReadError("the connection closed"), coded(503, "BACKEND_UNAVAILABLE"), page()],
    ids=["no response", "a 503", "a page"],
)
async def test_an_unanswered_erasure_request_the_ledger_does_not_show_is_not_sent_again(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    unanswered: Any,
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    # The server ran nothing for the first request, the team namespace's.
    server.script[("erasure.request", 1)] = unanswered
    assert await cleanup(kf, path) == 1
    record = read(path)
    team, own = record["erasures"]
    assert (team["namespace"], team["erasure_id"], team["status"]) == (TEAM, "", "requested")
    assert (own["namespace"], own["status"]) == (OWN, "completed")
    assert record["cleanup"] == "failed" and TEAM not in record["remains"][0]
    assert len(server.ops("erasure.list")) == kf.VISIBILITY_READS
    said = capsys.readouterr().err
    assert f"{TEAM}: erasure.list shows no erasure of it and none is asked again" in said

    # A later pass reads the ledger again and asks for nothing.
    assert await cleanup(kf, path) == 1
    assert erased(server) == [TEAM, OWN] and read(path)["erasures"] == record["erasures"]

    # The way out the message names: without the entry, the next pass asks.
    record["erasures"].remove(team)
    path.write_text(json.dumps(record))
    assert await cleanup(kf, path) == 0
    assert erased(server) == [TEAM, OWN, TEAM] and read(path)["cleanup"] == "completed"


async def test_a_refused_erasure_request_is_asked_again_by_a_later_pass(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    server.script[("erasure.request", 1)] = coded(403, "AUTH_INSUFFICIENT")
    assert await cleanup(kf, path) == 1
    # A refusal says the server erased nothing: the file keeps no entry for it.
    record = read(path)
    assert (record["cleanup"], record["erasures"]) == ("failed", [])
    assert "cleanup: a call was refused: 403 AUTH_INSUFFICIENT" in capsys.readouterr().err
    assert await cleanup(kf, path) == 0
    assert erased(server) == [TEAM, TEAM, OWN]


async def test_a_status_read_that_does_not_find_the_erasure_changes_nothing_recorded(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    # The reviewer's first two status reads reach a replica that lacks the erasure.
    server.script[("erasure.request", 1)] = lambda loom: loom.lag(REVIEWER, "erasure.status", 2)
    assert await cleanup(kf, path) == 0
    first = read(path)
    assert len(server.ops("erasure.status", REVIEWER)) == 3
    assert [e["status"] for e in first["erasures"]] == ["completed", "completed"]

    # A pass that never finds them fails, and the file keeps what it recorded.
    monkeypatch.setattr(kf, "ERASURE_READS", 3)
    kept = dict(server.state["erasures"])
    server.state["erasures"].clear()
    assert await cleanup(kf, path) == 1
    failed = read(path)
    assert failed["cleanup"] == "failed" and failed["erasures"] == first["erasures"]
    assert "not found by erasure.status" in capsys.readouterr().err
    server.state["erasures"].update(kept)
    assert await cleanup(kf, path) == 0 and erased(server) == [TEAM, OWN]


async def test_no_token_reaches_the_result_file_or_a_stream(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    assert (await run(kf, path))[0] == 0
    assert await cleanup(kf, path) == 0
    printed = capsys.readouterr()
    # The whole token, and its claims alone.
    secrets = [part for key in tokens().values() for part in (key, key.split(".")[1])]
    for text in (path.read_text(), printed.out, printed.err):
        assert not [secret for secret in secrets if secret in text]


SECRET = tokens()["curator"]
RESULT = ["--result", "result.json"]
INVALID = "a value is missing or not accepted; see --help"
# A command line the example does not take, and the error it prints. `cleanup` has no
# flag for the curator's key, so the word after that flag is a token.
USAGE: list[tuple[str, list[str], str]] = [
    (
        "a key flag the command lacks",
        ["cleanup", *RESULT, "--curator-api-key", SECRET],
        "unrecognized arguments: --curator-api-key and 1 value",
    ),
    (
        "a key flag the command lacks, with =",
        ["cleanup", *RESULT, f"--curator-api-key={SECRET}"],
        "unrecognized arguments: --curator-api-key",
    ),
    (
        "a mistyped key flag",
        ["run", *RESULT, "--reviewer-api-ky", SECRET],
        "unrecognized arguments: --reviewer-api-ky and 1 value",
    ),
    ("a stray word", ["run", *RESULT, SECRET], "unrecognized arguments: 1 value"),
    (
        "an abbreviated flag",
        ["run", *RESULT, f"--re={SECRET}"],
        "unrecognized arguments: --re",
    ),
    (
        "a key flag before the command",
        ["--reviewer-api-key", SECRET, "run", *RESULT],
        f"argument command: {INVALID}",
    ),
    (
        "a value for a flag that takes none",
        ["cleanup", *RESULT, f"--accept-org-cache-loss={SECRET}"],
        f"argument --accept-org-cache-loss: {INVALID}",
    ),
    (
        "a key flag without its value",
        ["run", *RESULT, "--curator-api-key"],
        f"argument --curator-api-key: {INVALID}",
    ),
    (
        "no result file",
        ["run", "--curator-api-key", SECRET],
        "a command, run or cleanup, and its --result are required",
    ),
]


@pytest.mark.parametrize("argv,said", [row[1:] for row in USAGE], ids=[row[0] for row in USAGE])
async def test_a_usage_error_names_options_and_prints_no_other_word(
    kf: ModuleType,
    server: ScriptedLoom,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    said: str,
) -> None:
    with pytest.raises(SystemExit) as usage:
        await kf.main(argv)
    printed = capsys.readouterr()
    # The whole token, and its claims alone.
    for text in (printed.out, printed.err):
        assert SECRET not in text and SECRET.split(".")[1] not in text
    assert usage.value.code == 2 and printed.err.rstrip().endswith(f"error: {said}")
    assert not server.calls


def test_an_unrecognized_word_is_named_only_when_it_has_the_form_of_an_option(
    kf: ModuleType,
) -> None:
    assert kf.unrecognized(["--curator-api-key", SECRET]) == "--curator-api-key and 1 value"
    assert kf.unrecognized(["--a=1", "--a", "--b-c", "v", "w"]) == "--a, --b-c and 2 values"
    assert kf.unrecognized(["--only"]) == "--only"
    # None of these has the form: each is counted, and none is printed.
    assert kf.unrecognized(["-x", "--Upper", "--9", "--", "--a_b=1", SECRET]) == "6 values"


async def test_a_password_in_the_base_url_reaches_neither_the_file_nor_a_stream(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = "http://operator:a-password@example.invalid"
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    # The client sends the userinfo as its credentials, so the server verifies no token.
    path = tmp_path / "result.json"
    assert await kf.main(["run", *arguments(path, base=held), *names]) == 3
    assert read(path)["run"]["base_url"] == BASE

    # A run's deployment is the same one with or without the userinfo.
    passed = tmp_path / "passed.json"
    assert (await run(kf, passed))[0] == 0
    assert await cleanup(kf, passed, base=held) == 1
    assert await cleanup(kf, passed, base="http://operator:a-password@another.invalid") == 3
    printed = capsys.readouterr()
    assert f"--base-url: the run used {BASE}" in printed.err
    assert "cleanup: a call was refused: 401 AUTH_INVALID" in printed.err
    for text in (path.read_text(), passed.read_text(), printed.out, printed.err):
        assert "a-password" not in text


@pytest.mark.parametrize(
    "changed,said",
    [
        ({"base": ""}, "--base-url: not set"),
        ({"base": "http://another.invalid"}, f"--base-url: the run used {BASE}"),
        ({"base": "http://[::1"}, f"--base-url: the run used {BASE}"),
        # It reads as the run's address, and the client does not take it.
        ({"base": " " + BASE}, "--base-url: not an http or https URL with a host"),
        ({"keys": owners(reviewer="")}, "--reviewer-api-key: not set"),
        ({"keys": owners(reporter="")}, "--reporter-api-key: not set"),
    ],
    ids=[
        "no base URL",
        "another base URL",
        "no URL at all",
        "the run's URL after a space",
        "no reviewer key",
        "no reporter key",
    ],
)
async def test_cleanup_refuses_a_server_or_a_credential_it_was_not_given(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: dict[str, Any],
    said: str,
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    sent = len(server.calls)
    # What the SDK would use in place of an input left empty.
    monkeypatch.setenv("LOOM_BASE_URL", BASE)
    monkeypatch.setenv("LOOM_API_KEY", tokens()["reviewer"])
    capsys.readouterr()
    assert await cleanup(kf, path, **changed) == 3
    assert f"cleanup: refused: {said}" in capsys.readouterr().err
    assert len(server.calls) == sent and read(path)["cleanup"] == "not_run"


async def test_cleanup_fails_when_a_namespace_the_run_registered_is_absent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    await run(kf, path)
    # A deployment that answers at the run's address and does not hold its namespaces.
    server.state["namespaces"].clear()
    assert await cleanup(kf, path) == 1
    record = read(path)
    assert (record["cleanup"], record["erasures"], record["remains"]) == ("failed", [], [])
    assert not server.ops("erasure.request")
    said = capsys.readouterr().err
    assert all(f"{name}: absent, though the run registered it" in said for name in (TEAM, OWN))


async def test_a_result_file_that_holds_a_run_is_not_replaced(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    # A run that stopped in preflight registered nothing: its file may be replaced.
    code, _ = await run(kf, path, tokens(curator=token(CURATOR, [TEAM], ["admin"])))
    assert code == 3
    code, held = await run(kf, path)
    assert code == 0
    sent = len(server.calls)
    code, after = await run(kf, path)
    assert code == 3 and after == held and len(server.calls) == sent


# ---- the fixture -------------------------------------------------------------------------


def test_the_fixture_is_in_the_source_distribution(kf: ModuleType) -> None:
    project = tomllib.loads((ROOT / "sdk/python/pyproject.toml").read_text())
    assert "/examples" in project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    assert kf.FIXTURE == ROOT / "sdk/python/examples/knowledge_factory_fixture"
    listed = [*kf.FIXTURE_FILES]
    for path in siblings():
        listed += getattr(load_example(path.name), "FIXTURE_FILES", ())
    assert len(listed) == len(set(listed))
    shipped = {p.relative_to(kf.FIXTURE).as_posix() for p in kf.FIXTURE.rglob("*") if p.is_file()}
    assert shipped == set(listed)


def test_every_example_module_is_in_the_source_distribution() -> None:
    project = tomllib.loads((ROOT / "sdk/python/pyproject.toml").read_text())
    build = project["tool"]["hatch"]["build"]
    assert "/examples" in build["targets"]["sdist"]["include"]
    # No exclude at all: one is matched as an ignore file's line, which this test cannot
    # reproduce. The build's own listing is the check once an exclude is needed.
    assert "exclude" not in build and "exclude" not in build["targets"]["sdist"]


def test_the_fixture_definition_has_no_null_field(kf: ModuleType) -> None:
    fixture, found = kf.load_fixture()
    assert not found

    def nulls(value: Any) -> bool:
        if isinstance(value, dict):
            return any(nulls(item) for item in value.values())
        if isinstance(value, list):
            return any(nulls(item) for item in value)
        return value is None

    curation = fixture["curation.json"]
    for value in (fixture["definition.json"], curation["candidate"], curation["amended"]):
        assert set(value) == {"term", "aliases", "body", "source_column"} and not nulls(value)
    assert fixture["definition.json"]["source_column"] not in fixture["numbers/week-1.json"]
    assert curation["amended"]["source_column"] in fixture["numbers/week-2.json"]
    assert curation["supporting_sentence"] in fixture["data-dictionary.md"]


async def test_the_fixture_definition_promotes(kf: ModuleType) -> None:
    fixture, _ = kf.load_fixture()
    curation = fixture["curation.json"]
    for value in (fixture["definition.json"], curation["candidate"], curation["amended"]):
        assert value["term"] == "active account"
        assert await detect_level(json.dumps(value)) in ("", "low")
