"""The knowledge factory example on a scripted server: preflight, the stages, the result
document and the cleanup, with no store."""

from __future__ import annotations

import ast
import base64
import copy
import functools
import inspect
import json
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
        "run.get",
        "audit.list",
        "memory.search",
        "memory.proposals",
        "memory.provenance",
        "erasure.status",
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


def actor(who: dict[str, Any]) -> str:
    return ("process:" if who["sa"] else "human:") + str(who["sub"])


class ScriptedLoom:
    """Plays Loom for the ops the example calls. `script[(op, n)]` replaces the answer to
    the n-th call of `op` with a response or an error, or runs a function after it.
    `lag` serves one subject's reads of one op from the state before the last write.
    `wrong` names what this server gets wrong: an op whose role gate is off, or one of
    the behaviours of `FAULTS`."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: dict[tuple[str, int], Any] = {}
        self.wrong: set[str] = set()
        self.lacks_ops: set[str] = set()
        self.lacks_fields: set[tuple[str, str]] = set()
        self.trace_log = False
        self.trace_late = 0
        self.erasure: dict[str, Any] = {"status": "completed", "residue_count": 0}
        tables = ("namespaces", "grants", "rows", "shared", "documents", "runs", "erasures")
        self.state: dict[str, Any] = {name: {} for name in tables} | {"audit": []}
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
        if callable(scripted):
            scripted(self)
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

    def on_memory_set(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        current, match = self.row(body), body.get("if_match_sha256")
        held = current["content_sha256"] if current else "absent"
        if match and match != held and "stale write" not in self.wrong:
            return 409, refusal("PRECONDITION_FAILED", current_sha256=held if current else "")
        row = self.write(
            who,
            body,
            body["value"],
            status="proposed" if body.get("proposed") else "active",
            memory_type=body.get("memory_type") or "semantic",
            source_resource_id=body.get("source_resource_id") or "",
        )
        return 200, {name: row[name] for name in ("memory_key", "content_sha256", "status")}

    def on_memory_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        row = self.row(body)
        if row is None:
            return 200, {"found": False}
        # As the server answers: the row's fields, and not the key the request named.
        served = {name: value for name, value in row.items() if name != "memory_key"}
        return 200, {"found": True, **served, "version_text": str(row["version"])}

    def on_memory_promote(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        row = self.row(body)
        stale = body["approved_sha256"] != row["content_sha256"]
        if stale and "stale approval" not in self.wrong:
            return 409, refusal("PRECONDITION_FAILED", current_sha256=row["content_sha256"])
        shared = {name: row[name] for name in ("memory_key", "value", "content_sha256")}
        shared.update(promoted_by=actor(who), rationale=body["rationale"], mechanism="review")
        shared.update(promotion_event=self.new_id(), namespace=body["namespace"])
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
        shared = self.state["shared"][body["namespace"] + "|" + body["memory_key"]]
        names = ("promoted_by", "rationale", "promotion_event", "mechanism")
        return 200, {name: shared[name] for name in names}

    def on_memory_search(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        query = body["query"].lower()
        hits = []
        for shared in self.state["shared"].values():
            names = [shared["value"]["term"], *shared["value"]["aliases"]]
            named = any(re.search(rf"\b{re.escape(name.lower())}\b", query) for name in names)
            governed = self.governed(shared) or "search stays governed" in self.wrong
            if shared["namespace"] == body["namespace"] and named and governed:
                text = json.dumps(shared["value"])
                hit = {"memory_key": shared["memory_key"], "governed": True, "agent": "_shared"}
                hits.append({**hit, "version": 0, "content_excerpt": text})
        served = {hit["memory_key"] for hit in hits}
        words = set(re.findall(r"[a-z]+", query))
        statuses = {"active", "proposed"} if "search serves proposals" in self.wrong else {"active"}
        for key, row in self.state["rows"].items():
            text = json.dumps(row["value"])
            ordinary = row["status"] in statuses and row["memory_type"] != "reflection"
            if not key.startswith(body["namespace"] + "|") or row["memory_key"] in served:
                continue
            if ordinary and words & set(re.findall(r"[a-z]+", text.lower())):
                hit = {"memory_key": row["memory_key"], "agent": row["agent"]}
                hits.append({**hit, "version": row["version"], "content_excerpt": text})
        if call["run"] in self.state["runs"]:
            self.state["runs"][call["run"]]["searched"] += [hit["memory_key"] for hit in hits]
        return 200, {"results": hits, "term_leg": "complete"}

    def on_memory_proposals(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        rows = self.state["rows"].items()
        listed = [r for k, r in rows if k.startswith(body["namespace"] + "|")]
        return 200, {"proposals": [row for row in listed if row["status"] == "proposed"]}

    def on_memory_proposal_decide(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        decided = 0
        for key, row in self.state["rows"].items():
            mine = (
                key.startswith(body["namespace"] + "|") and row["memory_key"] in body["memory_keys"]
            )
            if mine and row["status"] == "proposed":
                row["status"] = "active" if body["decision"] == "accept" else "rejected"
                decided += 1
        self.audited("memory.proposal_decide", who, call)
        return 200, {"decided": decided}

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
        credit = {"used_applied": len(used), "evidence_applied": 0, "harm_applied": harm}
        return 200, {**credit, "procedure_runs_recorded": 0}

    def on_run_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        run = self.state["runs"][body["run_id"]]
        # A trace row is written after its search answered: the first reads lack it.
        late = self.trace_log and self.trace_late > 0
        self.trace_late -= int(late)
        keys = list(dict.fromkeys(run["searched"])) if self.trace_log and not late else []
        recalled = len(keys) if self.trace_log else -1
        return 200, {"run": run, "recalled": recalled, "recalled_keys": keys}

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
        runs = self.state["runs"].items()
        self.state["runs"] = {k: v for k, v in runs if v["namespace"] != namespace}
        erasure_id = self.new_id()
        self.state["erasures"][erasure_id] = dict(self.erasure)
        return 200, {"erasure_id": erasure_id, **self.erasure}

    def on_erasure_status(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        return 200, {"erasure_id": body["erasure_id"], **self.state["erasures"][body["erasure_id"]]}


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


def read(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text()))


async def run(
    kf: ModuleType, path: Path, keys: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    """Run the example; return its exit code and the result file."""
    names = ["--org", ORG, "--team-namespace", TEAM, "--reporter-namespace", OWN]
    code = await kf.main(["run", *arguments(path, keys), *names])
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
    return int(await kf.main(["cleanup", *arguments(path, keys, base), *flags]))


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
    assert last == "7 of 16 coverage entries exercised; qualified: false"


async def test_coverage_has_one_source_and_qualified_follows_the_gating_entries(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    assert result["coverage"] == kf.COVERAGE and result["qualified"] is False
    staged = {entry["stage"] for entry in result["stages"]}
    checked = {check["stage"] for check in result["checks"]}
    for name, entry in kf.COVERAGE.items():
        if entry["kind"] == "stage":
            assert name in staged
            assert (name in checked) == entry["exercised"]
            status = stage(result, name)["status"]
            assert (status == "not_exercised") == (not entry["exercised"])
        if not entry["exercised"]:
            assert entry["needs"]
    assert "control_unaffected_by_the_correction" in checks(result)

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
    await cleanup(kf, tmp_path / "result.json")
    called = {call["op"] for call in server.calls}
    assert called - {"ops.capabilities"} == set(kf.NEEDS)
    for op, fields in kf.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
    experimental = {op for op in kf.NEEDS if OPERATIONS_BY_NAME[op].maturity == "experimental"}
    line = next(ln for ln in GUIDE.read_text().splitlines() if "marked `experimental`" in ln)
    assert set(re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)`", line)) == experimental


def test_the_example_imports_nothing_from_server() -> None:
    imported = set()
    for node in ast.walk(ast.parse(EXAMPLE.read_text())):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported - set(sys.stdlib_module_names) == {"loom"}


async def test_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    await run(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(kf.NEEDS))
    searches = server.ops("memory.search")
    assert len(searches) == 4
    for call in searches:
        body = call["body"]
        sent = {name: body[name] for name in kf.SEARCH}
        assert sent == kf.SEARCH and "memory_type" not in body
        assert (body["rerank"], body["retrieval_budget"]) == ("none", "fast")
        assert (body["namespace_scope"], body["bodies"]) == ("this", "unit")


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


async def test_every_link_is_typed_and_labelled(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    links = result["links"]
    assert [link["name"] for link in links] == [
        "problem",
        "problem_to_correction",
        "source_evidence",
        "correction",
        "review",
        "published_revision",
        "published_to_later_run",
        "later_outcome",
    ]
    for link in links:
        assert set(link) == {"name", "ref", "held_by", "read"}
        assert link["ref"]["kind"] in {"run", "text", "document", "memory", "promotion"}
        assert link["held_by"] in {"loom", "client"} and link["read"]
    client = {link["name"] for link in links if link["held_by"] == "client"}
    assert client == {"problem_to_correction", "published_to_later_run"}
    by_name = {link["name"]: link["ref"] for link in links}
    assert by_name["correction"]["author"] == f"process:{CURATOR}"
    assert by_name["review"]["promoted_by"] == f"human:{REVIEWER}"
    assert by_name["problem"]["run_id"] == result["runs"]["run_1"]["run_id"]
    assert by_name["later_outcome"]["run_id"] == result["runs"]["run_2"]["run_id"]


async def test_a_refusal_a_grade_and_the_window_search_carry_their_request_id(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    ids = {check["name"]: check["request_id"] for check in result["checks"]}
    # The searches in order: run 1's, the review window's, the proposal's, run 2's.
    decided = {
        "curator_promote_refused": server.ops("memory.promote", CURATOR)[0],
        "stale_write_refused_with_the_current_hash": server.ops("memory.set", CURATOR)[1],
        "stale_approval_refused_with_the_current_hash": server.ops("memory.promote", REVIEWER)[1],
        "window_no_hit_governed": server.ops("memory.search")[1],
        "run_1_graded_once": server.ops("run.grade")[0],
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
    revisions += [run["control"]["revision"] for run in result["runs"].values()]
    revisions += [link["ref"] for link in result["links"] if "version" in link["ref"]]
    versions = [found["version"] for found in revisions if isinstance(found, dict)]
    assert len(versions) == 7 and all(isinstance(version, str) for version in versions)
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
    "answer,named,code",
    [
        (coded(503, "BACKEND_UNAVAILABLE"), ("token", "reviewer"), 3),
        (not_routed(), ("op", "ops.capabilities"), 4),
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
) -> None:
    # The first capabilities read is the reviewer's.
    server.script[("ops.capabilities", 1)] = answer
    exit_code, result = await run(kf, tmp_path / "result.json")
    assert exit_code == code and misses(result) == {named}
    found = stage(result, "preflight")["misses"][0]
    assert found["detail"].startswith(f"ops.capabilities: {answer.status_code}")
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
    (
        "503 BACKEND_UNAVAILABLE",
        lambda s: s.script.update({("run.begin", 1): coded(503, "BACKEND_UNAVAILABLE")}),
        "failed",
        1,
    ),
    (
        "409 PRECONDITION_FAILED",
        lambda s: s.script.update({("run.begin", 1): coded(409, "PRECONDITION_FAILED")}),
        "failed",
        1,
    ),
    (
        "403 AUTH_INSUFFICIENT",
        lambda s: s.script.update({("run.begin", 1): coded(403, "AUTH_INSUFFICIENT")}),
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
    assert code == 1 and stage(result, "run_2")["status"] == "failed"
    assert checks(result)["run_2_first_result_governed"] is False
    assert stage(result, "run_2")["served"]["governed"] is False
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

    # A server that records what it returned to a run: the labelled search, by key.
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
    assert kf.evidence_shown({**graded, "recalled": -1}, "pass") is True
    assert kf.evidence_shown({**graded, "recalled": 1}, "pass") is True
    assert kf.evidence_shown({**graded, "recalled": 0}, "pass") is False
    assert kf.evidence_shown({**graded, "recalled": 1}, "fail") is False

    # The grader's reads of run 1 pass; the evidence reads then lack the trace twice.
    server.trace_log = True
    server.script[("run.grade", 2)] = lambda loom: setattr(loom, "trace_late", 2)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    assert all(found["returned"]["count"] == 2 for found in result["runs"].values())
    evidence = stage(result, "evidence")["request_ids"]
    reads = [c for c in server.ops("run.get", REPORTER) if c["request_id"] in evidence]
    assert len(reads) == 4


async def test_the_control_question_is_unaffected_by_the_correction(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    _, result = await run(kf, tmp_path / "result.json")
    first, second = (result["runs"][name]["control"] for name in ("run_1", "run_2"))
    assert first == second and first["grade"] == "pass"
    assert first["revision"]["key"] == kf.PROCEDURE_KEY
    assert checks(result)["control_unaffected_by_the_correction"] is True
    # The two runs differ in the definition's grade, not in the control's.
    grades = [result["runs"][name]["graded"]["grade"] for name in ("run_1", "run_2")]
    assert grades == ["fail", "pass"]


async def test_a_changed_control_row_fails_the_control_check(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def rewrite(loom: ScriptedLoom) -> None:
        row = loom.state["rows"][f"{TEAM}|-|{kf.PROCEDURE_KEY}"]
        row.update(version=row["version"] + 1, content_sha256="0" * 64)

    server.script[("memory.promote", 5)] = rewrite
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 1 and checks(result)["control_unaffected_by_the_correction"] is False


async def test_no_sent_or_returned_text_holds_a_fixture_number(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    fixture, _ = kf.load_fixture()
    assert kf.fixture_numbers(fixture) == {"1200", "804", "1260", "819", "67.0", "65.0"}
    text = "1200 accounts, 65.0 %, 12000, a1200, 1200.5, v 804."
    assert kf.numbers_in({"a": [text, 1260]}) == {"1200", "65.0", "12000", "1200.5", "804"}
    ids = "0000000000001200 2026-12-04T10:12:00.804 00000000-0000-0000-0000-000000001200"
    assert kf.numbers_in(ids) == set()

    def leak(loom: ScriptedLoom) -> None:
        row = loom.state["rows"][f"{TEAM}|-|{kf.PROCEDURE_KEY}"]
        row["value"]["steps"].append("Expect about 1200 accounts.")

    server.script[("procedure.add", 1)] = leak
    code, result = await run(kf, tmp_path / "result.json")
    leaked = next(c for c in result["checks"] if c["name"] == "no_fixture_number_in_loom_text")
    assert code == 1 and leaked["passed"] is False
    assert "memory.get returned 1200" in leaked["detail"]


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


async def test_a_curator_that_reads_the_reporters_namespace_fails_the_run(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    def grant(loom: ScriptedLoom) -> None:
        loom.state["grants"][OWN][CURATOR] = "viewer"

    server.script[("namespace.register", 1)] = grant
    code, result = await run(kf, tmp_path / "result.json")
    failed = {name for name, passed in checks(result).items() if not passed}
    assert code == 1 and failed >= {
        "reporter_holds_the_only_grant_on_its_namespace",
        "curator_reporter_namespace_refused",
    }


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
        "memory.proposal_decide": 2,
    }
    assert {op: len(server.ops(op)) for op in once} == once
    promoted = [c["body"]["approved_sha256"] for c in server.ops("memory.promote", REVIEWER)]
    assert len(promoted) == 3 and len(set(promoted)) == 3
    assert len({c["body"]["run_id"] for c in server.ops("run.complete")}) == 2


async def test_a_refused_write_is_not_sent_again(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    server.script[("run.complete", 1)] = coded(503, "OVERLOADED")
    code, result = await run(kf, tmp_path / "result.json")
    assert (
        code == 1 and stage(result, "run_1")["detail"] == "run.complete as reporter: 503 OVERLOADED"
    )
    assert len(server.ops("run.complete")) == 1 and not server.ops("run.grade")


async def test_the_grade_is_sent_once_after_the_run_closed(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # The reviewer's first two reads of run 1 still show it active.
    server.script[("run.complete", 1)] = lambda loom: loom.lag(REVIEWER, "run.get", 2)
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0
    run_1 = result["runs"]["run_1"]["run_id"]
    order = [c["op"] for c in server.calls if c["body"].get("run_id") == run_1]
    assert order[:6] == ["run.complete", "run.get", "run.get", "run.get", "run.grade", "run.get"]
    assert len(server.ops("run.grade")) == 2 and checks(result)["run_1_graded_once"] is True
    graded = server.ops("run.grade")[0]["body"]
    assert (graded["grade"], graded["source"]) == ("fail", "fixture-grader")


async def test_positive_reads_poll_and_report_not_visible_in_time(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path
) -> None:
    # After the second promotion the reporter's replica lags for two searches.
    server.script[("memory.promote", 5)] = lambda loom: loom.lag(REPORTER, "memory.search", 2)
    code, result = await run(kf, tmp_path / "result.json")
    served = stage(result, "run_2")["served"]
    assert code == 0 and served["governed"] and served["text_equals_approved"]
    run_2 = result["runs"]["run_2"]["run_id"]
    assert len([c for c in server.ops("memory.search") if c["run"] == run_2]) == 3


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
    reporter = [
        (c["op"], c["body"].get("memory_key", "")) for c in review if c["subject"] == REPORTER
    ]
    keyed = ("memory.get", kf.DEFINITION_KEY)
    assert reporter[:4] == [keyed, keyed, keyed, ("memory.search", "")]
    # The proposal is read by key before the search that must not return it.
    assert reporter[-2:] == [("memory.get", kf.PERSONAL_KEY), ("memory.search", "")]
    assert result["observations"]["candidate_readable_by_ordinary_read"] is True


@pytest.mark.parametrize("landed", [True, False])
async def test_a_lost_promote_response_is_recovered_by_a_read_and_never_resent(
    kf: ModuleType, server: ScriptedLoom, tmp_path: Path, landed: bool
) -> None:
    lost = httpx.ReadError("the connection closed before the response")

    def after(loom: ScriptedLoom) -> None:
        raise lost

    # The fifth promotion is the reviewer's approval of the amended text.
    server.script[("memory.promote", 5)] = after if landed else lost
    code, result = await run(kf, tmp_path / "result.json")
    assert len(server.ops("memory.promote", REVIEWER)) == 3
    assert server.ops("memory.promote")[-1]["subject"] == REVIEWER
    publication = stage(result, "publication")
    if landed:
        assert code == 0 and publication["status"] == "passed"
        event = server.state["shared"][f"{TEAM}|{kf.DEFINITION_KEY}"]["promotion_event"]
        assert result["ids"]["promotion_events"][-1] == event
        assert checks(result)["promotion_audited_to_the_reviewer"] is True
    else:
        assert code == 1 and publication["status"] == "failed"
        assert "memory.promote got no answer" in publication["detail"]
        assert stage(result, "run_2")["status"] == "not_run"


# ---- a check fails when the server gets its property wrong ---------------------------------


def published(loom: ScriptedLoom) -> tuple[dict[str, Any], dict[str, Any]]:
    """The one promoted definition and its source row."""
    shared = next(iter(loom.state["shared"].values()))
    return shared, loom.row(shared, agent="-")


def approver_as_author(loom: ScriptedLoom) -> None:
    published(loom)[1]["actor"] = f"human:{REVIEWER}"


def process_as_approver(loom: ScriptedLoom) -> None:
    published(loom)[0]["promoted_by"] = f"process:{REVIEWER}"


def audited_to_another(loom: ScriptedLoom) -> None:
    loom.state["audit"][-1]["actor"] = CURATOR


def wrong(name: str) -> Callable[[ScriptedLoom], None]:
    return lambda loom: loom.wrong.add(name)


def after(op: str, call: int, change: Callable[[ScriptedLoom], None]) -> Any:
    return lambda loom: loom.script.update({(op, call): change})


# What the server gets wrong, and the checks that must fail on it. The fifth promotion
# is the reviewer's approval of the amended text.
FAULTS: list[tuple[str, Callable[[ScriptedLoom], None], set[str]]] = [
    (
        "a writer's promotion is admitted",
        wrong("memory.promote"),
        {"curator_promote_refused", "reporter_promote_refused"},
    ),
    (
        "a writer's decision on its own proposal is admitted",
        wrong("memory.proposal_decide"),
        {"curator_proposal_accept_refused"},
    ),
    (
        "a write against a superseded hash is accepted",
        wrong("stale write"),
        {"stale_write_refused_with_the_current_hash"},
    ),
    (
        "an approval of a superseded hash is accepted",
        wrong("stale approval"),
        {"stale_approval_refused_with_the_current_hash"},
    ),
    (
        "the list keeps a changed definition governed",
        wrong("list stays governed"),
        {"window_definition_lapsed_changed"},
    ),
    (
        "a search serves a changed definition as governed",
        wrong("search stays governed"),
        {"window_no_hit_governed"},
    ),
    ("a search serves a proposal", wrong("search serves proposals"), {"proposal_not_served"}),
    (
        "the promotion makes the approver the author",
        after("memory.promote", 5, approver_as_author),
        {"author_is_the_curator"},
    ),
    (
        "the lineage names a process as the approver",
        after("memory.promote", 5, process_as_approver),
        {"promoted_by_is_the_human_reviewer"},
    ),
    (
        "the promotion is audited to another subject",
        after("memory.promote", 5, audited_to_another),
        {"promotion_audited_to_the_reviewer"},
    ),
    (
        "the grade of run 1 is audited to another subject",
        after("run.grade", 1, audited_to_another),
        {"run_1_grader_is_the_reviewer"},
    ),
    (
        "the grade of run 2 is audited to another subject",
        after("run.grade", 2, audited_to_another),
        {"run_2_grader_is_the_reviewer"},
    ),
]


@pytest.mark.parametrize("fault,arrange,named", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: ScriptedLoom,
    tmp_path: Path,
    fault: str,
    arrange: Callable[[ScriptedLoom], None],
    named: set[str],
) -> None:
    arrange(server)
    code, result = await run(kf, tmp_path / "result.json")
    failed = {name for name, passed in checks(result).items() if not passed}
    assert code == 1 and named <= failed, fault
    stages = {check["stage"] for check in result["checks"] if check["name"] in named}
    assert [stage(result, name)["status"] for name in stages] == ["failed"]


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

    # The cleanup acts with the two tokens that erased; the curator's is not needed.
    assert await cleanup(kf, path, keys=tokens(curator="")) == 0
    second = read(path)
    assert len(server.ops("erasure.request")) == 2
    assert second["erasures"] == first["erasures"] and second["cleanup"] == "completed"
    # The cleanup keeps the run's own record.
    assert second["status"] == "passed" and second["checks"] == first["checks"]


STOPS = [
    "preflight",
    "setup",
    "run_1",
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
    assert [
        name for name in kf.STAGES if kf.COVERAGE.get(name, {"exercised": True})["exercised"]
    ] == STOPS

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


@pytest.mark.parametrize(
    "changed,said",
    [
        ({"base": ""}, "--base-url: not set"),
        ({"base": "http://another.invalid"}, f"--base-url: the run used {BASE}"),
        ({"keys": tokens(reviewer="")}, "--reviewer-api-key: not set"),
        ({"keys": tokens(reporter="")}, "--reporter-api-key: not set"),
    ],
    ids=["no base URL", "another base URL", "no reviewer key", "no reporter key"],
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
    assert all((kf.FIXTURE / name).is_file() for name in kf.FIXTURE_FILES)
    shipped = {p.relative_to(kf.FIXTURE).as_posix() for p in kf.FIXTURE.rglob("*") if p.is_file()}
    assert shipped == set(kf.FIXTURE_FILES)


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
