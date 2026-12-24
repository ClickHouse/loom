"""Pin automatic sender provenance to the operation admission class."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from scripts.codegen.op_reach_census import _sdk_index
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.session_content_senders import collect, javascript_sites, python_sites

ROOT = Path(__file__).resolve().parents[2]
FLOOR = frozenset(
    {
        "conversation.append",
        "conversation.save_message",
        "conversation.create",
        "conversation.update",
        "memory.set_from_messages",
        "session.brief_save",
        "observe.record",
        "observe.crystallize",
        "working_memory.set",
        "working_memory.append",
        "run.begin",
        "run.complete",
        "run.progress",
        "decision.record",
        "run.intent",
        "code.outcome",
        "cost.record_turns",
        "ui.vitals",
        "context.pack",
        "code.search",
        "code.impact",
        "memory.for_file",
        "namespace.validate",
        "code.test_gate",
        "code.symbol",
        "code.outline",
        "code.enclosing",
        "tracker.duplicate_check",
        "memory.search",
        "memory.set",
        "memory.append_batch",
        "memory.bulk_set",
        "knowledge.search",
    }
)


def _unclassified(sites, classified, exceptions):
    return {site.key for site in sites if site.op not in classified} - set(exceptions)


def _changed_sources(root, pins):
    return {
        path
        for path, digest in pins.items()
        if not (root / path).is_file()
        or hashlib.sha256((root / path).read_bytes()).hexdigest() != digest
    }


def test_shipped_automatic_senders_have_an_admission_class_or_reviewed_exception():
    classified = {name for name, op in OPERATIONS_BY_NAME.items() if op.session_content}
    assert FLOOR <= classified, "Ops in FLOOR not registered with session_content"
    sites = collect(ROOT)
    reviewed = json.loads(Path(__file__).with_name("session_content_senders.json").read_text())
    exceptions = reviewed["sites"]
    assert not _unclassified(sites, classified, exceptions), (
        "Sends of ops not marked session_content with no entry in the JSON's sites"
    )
    assert set(exceptions) <= {site.key for site in sites if site.op not in classified}, (
        "Entries in the JSON's sites that match no send of an op not marked session_content"
    )
    assert not _changed_sources(ROOT, reviewed["reviewed_source_sha256"]), (
        "Pinned files whose digest differs or that are gone"
    )
    assert {site.path for site in sites if site.key in exceptions} <= set(
        reviewed["reviewed_source_sha256"]
    ), "Files of sends with an entry in the JSON's sites and no pin"
    categories = ("bootstrap", "delivery", "explicit", "reference", "scope")
    bad = sorted(
        key
        for key, entry in exceptions.items()
        if not isinstance(entry, dict)
        or not entry.get("reason")
        or entry.get("category") not in categories
    )
    assert not bad, f"Entries in the JSON's sites without a reason or a category in {categories}"


def test_edited_files_go_only_to_ops_that_take_them_as_session_content():
    note = (ROOT / "integrations/claude-code-plugin/lib/code-note.mjs").read_text()
    declared = re.search(r"SENT_OPS = new Set\(\[(.*?)\]\)", note, re.DOTALL)
    assert declared
    ops = [OPERATIONS_BY_NAME[name] for name in re.findall(r'"(.+?)"', declared[1])]
    assert ops
    fields = {"working_files", "working_deleted"}
    assert [op.name for op in ops if not fields <= op.input_model.model_fields.keys()] == []
    assert [
        op.name for op in ops if not (op.session_content or fields <= op.session_content_fields)
    ] == []


def test_independent_delivery_roots_are_present_in_the_actual_census():
    paths = {site.path for site in collect(ROOT)}
    assert {
        "frontend/src/lib/vitals.ts",
        "integrations/grep-shim/lib/shim.mjs",
        "integrations/cursor/cursor-session-hook.sh",
        "integrations/generic/ingest.sh",
        "server/cli/_ingest_http.py",
        "server/cli/_ingest_sessions.py",
        "sdk/python/loom/memory.py",
        *(
            f"integrations/{plugin}/{file}"
            for plugin in ("claude-code-plugin", "codex-plugin")
            for file in ("hooks/loom-capture.mjs", "lib/flush-job.mjs")
        ),
    } <= paths, "A delivery root has no send the census finds"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            '// post("manual.example", payload)\nconst example = \'post("manual.example", x)\';',
            set(),
        ),
        ('/* ignored\ncomment */\npostBounded("observe.record", body);', {"observe.record"}),
        ('const OP = "observe.record"; postBounded(OP, body);', {"observe.record"}),
        ('enqueue({op: "session.brief_save", body});', {"session.brief_save"}),
        ("fetch(`${base}/v1/ui.vitals`, {body: JSON.stringify(vitals)});", {"ui.vitals"}),
        ("httpFetch(`${base}/v1/observe.record`, {body});", {"observe.record"}),
        ("function post(op, body) {}\npost(name, body);", {"<dynamic>"}),
        (
            'fetch(key: string): Promise<Value> { return client.call("context.fetch", {key}); }',
            {"context.fetch"},
        ),
    ],
)
def test_javascript_sender_shapes(source, expected):
    assert {site.op for site in javascript_sites(source, "lib/only.mjs")} == expected


def test_new_library_send_and_changed_scope_payload_require_review():
    original = javascript_sites('post("code.repos", {repo});', "lib/scope.mjs")
    reviewed = {site.key: "scope" for site in original}
    assert not _unclassified(original, set(), reviewed)
    changed = javascript_sites('post("code.repos", {repo, prompt});', "lib/scope.mjs")
    assert _unclassified(changed, set(), reviewed)
    added = javascript_sites('post("new.capture", {prompt});', "lib/added.mjs")
    assert _unclassified(original | added, set(), reviewed)


def test_duplicate_calls_cannot_reuse_one_reviewed_exception():
    first = javascript_sites('post("knowledge.search", {query});', "lib/query.mjs")
    doubled = javascript_sites(
        'post("knowledge.search", {query}); post("knowledge.search", {query});', "lib/query.mjs"
    )
    assert len(doubled) == 2
    assert _unclassified(doubled, set(), {site.key: "explicit" for site in first})


def test_python_bound_methods_and_lexical_scope_are_part_of_the_census():
    classes = {"Memory": {"search": {"memory.search"}}}
    attrs = {"memory": "Memory"}
    source = """
async def explicit(self, query):
    return await runner(self.agent.memory.search, query)
async def automatic(self, messages):
    query = messages[-1].content
    return await runner(self.agent.memory.search, query)
"""
    sites = python_sites(source, "adapter.py", classes, attrs)
    assert len(sites) == 2
    assert {site.op for site in sites} == {"memory.search"}
    assert len({site.key for site in sites}) == 2


@pytest.mark.parametrize(
    ("operation", "body"),
    [
        ("conversation.append", '{"messages": messages}'),
        ("conversation.get", '{"thread_id": thread_id, "limit": 20}'),
    ],
)
def test_python_capture_wrapper_retains_literal_operation_and_payload_provenance(operation, body):
    source = f"""
async def flush(self, messages):
    return await self._capture_call("{operation}", {body})
"""
    sites = python_sites(source, "adapter.py", {}, {})
    assert {site.op for site in sites} == {operation}
    changed = python_sites(
        source.replace(body, body[:-1] + ', "other": extra}'), "adapter.py", {}, {}
    )
    assert {site.key for site in sites}.isdisjoint(site.key for site in changed)
    assert _unclassified(changed, set(), {site.key: "delivery" for site in sites})


def test_session_capture_producers_keep_their_named_operations_in_the_census():
    path = "sdk/python/loom/session.py"
    sites = python_sites((ROOT / path).read_text(), path, {}, {})
    assert {
        "context.pack",
        "conversation.get",
        "conversation.append",
        "memory.set_from_messages",
        "conversation.create",
    } <= {site.op for site in sites}, (
        "An op in this set has no send the census finds in sdk/python/loom/session.py"
    )


def test_cli_urllib_request_collects_the_formatted_url_operation():
    source = """
def post_turn(base, headers, body, *, use_import):
    if use_import:
        req = urllib.request.Request(f"{base}/v1/conversation.import", data=encoded)
    else:
        req = urllib.request.Request(f"{base}/v1/conversation.append", data=encoded)
    return urllib.request.urlopen(req)
"""
    sites = python_sites(source, "server/cli/_ingest_http.py", {}, {})
    assert {site.op for site in sites} == {"conversation.append", "conversation.import"}


def test_a_session_import_queues_its_transcript_to_the_extraction_op_alone():
    """Fails when the session import's automatic send of transcript windows leaves the
    census (a renamed entry, or `post_op` read by its first argument, the server URL), or
    goes to an op not marked session_content."""
    path = "server/cli/_ingest_sessions.py"
    sites = python_sites((ROOT / path).read_text(), path, {}, {})
    assert {site.op for site in sites} == {"memory.set_from_messages"}
    assert OPERATIONS_BY_NAME["memory.set_from_messages"].session_content
    source = """
def _queue(run, body):
    return post_op(run.base, run.headers, "conversation.append", body, timeout=30.0)
def _undo_call(target, body):
    return post_op(target.base, target.headers, "conversation.undo_import", body, timeout=1)
"""
    assert {site.op for site in python_sites(source, path, {}, {})} == {"conversation.append"}


def test_unchanged_call_with_changed_argument_provenance_invalidates_source_review(tmp_path):
    path = tmp_path / "adapter.py"
    path.write_text('query = request.query\nclient.call("knowledge.search", {"query": query})\n')
    pins = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}
    assert not _changed_sources(tmp_path, pins)
    path.write_text(
        'query = messages[-1].content\nclient.call("knowledge.search", {"query": query})\n'
    )
    assert _changed_sources(tmp_path, pins) == {path.name}


def test_a_deleted_pinned_file_reads_as_changed(tmp_path):
    path = tmp_path / "adapter.py"
    path.write_text('client.call("knowledge.search", {"query": query})\n')
    pins = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}
    path.unlink()
    assert _changed_sources(tmp_path, pins) == {path.name}


def test_a_client_method_that_sends_a_route_by_its_name_posts_that_op(tmp_path):
    """Fails when the SDK index loses a send whose route a module binds to a name, in the
    method's own module or in one it imports the name from: the sends of that method
    leave the census."""
    sdk = tmp_path / "sdk/python/loom"
    sdk.mkdir(parents=True)
    (sdk / "_routes.py").write_text('DOWNLOAD_ROUTE = "/v1/knowledge.download"\n')
    (sdk / "files.py").write_text(
        "from loom._routes import DOWNLOAD_ROUTE\n"
        'PLAN: Final = "/v1/compliance.export"\n'
        "class Files:\n"
        "    async def download(self, uri):\n"
        '        return await self.transport.request("GET", DOWNLOAD_ROUTE, params={"uri": uri})\n'
        "    async def plan(self, body):\n"
        "        return await self.transport.post(PLAN, body)\n"
    )
    assert _sdk_index(tmp_path)[0]["Files"] == {
        "download": {"knowledge.download"},
        "plan": {"compliance.export"},
    }
    assert _sdk_index(ROOT)[0]["KnowledgeClient"]["download"] == {"knowledge.download"}
