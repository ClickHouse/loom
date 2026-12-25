"""sdk/python/examples/migrate_agent_framework.py runs against a scripted server: it
publishes the report twice under one idempotency key with an empty label, reads it back
and deletes it, deletes it too when a check or a call fails, and exits 1 when a check
fails. Without LOOM_NAMESPACE it registers a new namespace with no owner first, and a
refused registration ends the run."""

from __future__ import annotations

import functools
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from loom import ValidationError

EXAMPLE = Path(__file__).resolve().parents[2] / "sdk/python/examples/migrate_agent_framework.py"


def load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migrate_agent_framework_example", EXAMPLE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass reads the module that defines it
    spec.loader.exec_module(module)
    return module


class Server:
    """Loom as the example sees it: `knowledge.upsert` stores a new revision for a new
    idempotency key and answers a repeated key as it answered the first."""

    def __init__(
        self,
        *,
        ignores_key: bool = False,
        unchecked: bool = False,
        refuses: bool = False,
        refuses_register: bool = False,
    ) -> None:
        self.ignores_key = ignores_key  # stores every upsert, as if each key were new
        self.unchecked = unchecked  # stores the report without computing its label
        self.refuses = refuses  # refuses the upsert 422
        self.refuses_register = refuses_register  # refuses namespace.register 422
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []  # (op, body, key)
        self.replies: dict[str, dict[str, Any]] = {}  # idempotency key → its answer
        self.docs: dict[str, dict[str, Any]] = {}  # source_uri → content and revision
        self.deleted: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("LOOM_ORG", "LOOM_NAMESPACE", "LOOM_AUTO_RUN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("LOOM_API_KEY", "k")
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(self)),
        )

    def __call__(self, req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        body = json.loads(req.content or b"{}")
        key = req.headers.get("Idempotency-Key")
        self.calls.append((op, body, key))
        uri = body.get("source_uri", "")
        if op == "namespace.register":
            if self.refuses_register:
                detail = {"code": "VALIDATION_FAILED", "reason": "owner_unknown"}
                return httpx.Response(422, json={"detail": detail})
            return httpx.Response(200, json={"registered": True})
        if op == "knowledge.upsert":
            if self.refuses:
                detail = {"code": "VALIDATION_FAILED", "reason": "derivation_required"}
                return httpx.Response(422, json={"detail": detail})
            if key in self.replies and not self.ignores_key:
                return httpx.Response(200, json=self.replies[key])
            revision = self.docs.get(uri, {}).get("revision", 0) + 1
            self.docs[uri] = {"content": body["content"], "revision": revision}
            reply = {
                "source_uri": uri,
                "revision": revision,
                "label_checked": not self.unchecked,
                "input_namespaces": [],
            }
            self.replies[str(key)] = reply
            return httpx.Response(200, json=reply)
        if op == "knowledge.get":
            doc = self.docs.get(uri)
            if doc is None:
                return httpx.Response(200, json={"found": False})
            return httpx.Response(200, json={"found": True, "complete": True, **doc})
        if op == "knowledge.bulk_delete":
            self.deleted += body["source_uris"]
            for gone in body["source_uris"]:
                self.docs.pop(gone, None)
            return httpx.Response(200, json={"deleted": [], "total_chunks_tombstoned": 0})
        return httpx.Response(404, json={"detail": {"code": "NOT_FOUND"}})

    def ops(self) -> list[str]:
        return [op for op, _, _ in self.calls]


async def test_every_check_passes_and_the_report_is_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server()
    server.install(monkeypatch)
    example = load_example()
    assert await example.main() == 0
    assert server.ops() == [
        "namespace.register",
        "knowledge.upsert",
        "knowledge.upsert",
        "knowledge.get",
        "knowledge.bulk_delete",
    ]
    register = server.calls[0][1]
    assert register["namespace"].startswith("py-example-")
    assert register["owner_email"] == "" and register["kind"] == "bench"
    first, again = (call for call in server.calls if call[0] == "knowledge.upsert")
    (uri,) = server.deleted
    # Both publishes send the same report, with an empty label, under the key of its address.
    assert first == again and first[2] == f"report:{uri}"
    assert first[1]["labels"] == [] and first[1]["content"] == example.BODY
    assert not server.docs
    out = capsys.readouterr().out
    assert f"{uri}: revision 1, {len(example.BODY)} characters" in out
    assert "all checks passed" in out


async def test_a_second_store_fails_the_run_and_the_report_is_still_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server(ignores_key=True)
    server.install(monkeypatch)
    assert await load_example().main() == 1
    out = capsys.readouterr().out
    assert "FAIL: the second publish answered other than the first" in out
    assert "FAIL: the report was stored 2 times" in out
    assert "2 check(s) failed" in out
    assert server.deleted and not server.docs


async def test_a_report_stored_without_its_label_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server(unchecked=True)
    server.install(monkeypatch)
    assert await load_example().main() == 1
    out = capsys.readouterr().out
    assert "FAIL: the report was not stored with an empty label" in out
    assert "1 check(s) failed" in out
    assert server.deleted and not server.docs


async def test_a_refused_publish_still_deletes_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server(refuses=True)
    server.install(monkeypatch)
    with pytest.raises(ValidationError):
        await load_example().main()
    assert server.ops() == ["namespace.register", "knowledge.upsert", "knowledge.bulk_delete"]


async def test_a_refused_registration_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    server = Server(refuses_register=True)
    server.install(monkeypatch)
    with pytest.raises(ValidationError):
        await load_example().main()
    assert server.ops() == ["namespace.register"]


async def test_a_namespace_loom_namespace_names_is_not_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server()
    server.install(monkeypatch)
    monkeypatch.setenv("LOOM_NAMESPACE", "team")
    assert await load_example().main() == 0
    assert server.ops()[0] == "knowledge.upsert" and "namespace.register" not in server.ops()
