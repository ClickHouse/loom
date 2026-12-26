"""A mail source's evidence: the mapping block that names the mailboxes and how each one's
type, conversion and credential reach are read, the reader's report of each mailbox, and
the turn's last commit, which carries the report only to a server that reads it and only
for a turn that names its mailboxes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from loom_source_worker import sync
from loom_source_worker.mapping import definition_digest, digest, load
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, run_turn
from loom_source_worker.sync_types import ReaderError, ToolDefinition, ToolResult
from turn_fakes import Loom, Pages

_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_COMMIT = jsonschema.Draft202012Validator(_WIRE["knowledge.source.worker.commit"]["input"])

_GET = ToolDefinition("get", {"type": "object"}, {"type": "object"}, True)
_MAILBOX = ToolDefinition("mailbox", {"type": "object"}, {"type": "object"}, True)
SHARED, LIST, USER = "help@example.com", "news@example.com", "kim@example.com"


def _mapping(**mailboxes: Any) -> dict[str, Any]:
    block = {
        "addresses": [SHARED, LIST, USER],
        "call": {
            "tool": "mailbox",
            "definition_sha256": definition_digest(_MAILBOX),
            "arguments": {"address": {"$value": "mailbox"}},
        },
        "result": "json_text",
        "type_path": ["kind"],
        "types": {"team_shared": "shared", "person": "user", "mailing_list": "list"},
        "converted_path": ["was"],
        "converted_from_user": ["person"],
        "scope_path": ["reach"],
        "scopes": {"scoped": "mailboxes", "tenant": "wider"},
        **mailboxes,
    }
    return {
        "version": 2,
        "link_origins": [],
        "limits": {"max_result_bytes": 100_000, "max_text_bytes": 10_000, "max_pages_per_turn": 8},
        "fetch": {
            "tool": "get",
            "definition_sha256": definition_digest(_GET),
            "arguments": {"id": {"$value": "document_id"}},
            "result": "json_text",
            "id_path": ["id"],
            "text_path": ["body"],
        },
        "removed": {"mode": "none"},
        "denied": {"is_error": True, "text_prefix": "Forbidden:"},
        "mailboxes": block,
    }


def test_a_mapping_without_mailboxes_keeps_its_digest() -> None:
    raw = _mapping()
    named = load(json.dumps(raw).encode())
    del raw["mailboxes"]
    plain = load(json.dumps(raw).encode())
    assert plain.mailboxes is None and named.mailboxes is not None
    assert digest(load(json.dumps({**raw, "mailboxes": None}).encode())) == digest(plain)
    assert digest(named) != digest(plain)


@pytest.mark.parametrize(
    "change",
    [
        {"addresses": ["Help@example.com"]},
        {"addresses": [SHARED, SHARED]},
        {"addresses": ["no address"]},
        {"addresses": []},
        {"call": {"tool": "mailbox", "definition_sha256": "a" * 64, "arguments": {}}},
        {
            "call": {
                "tool": "mailbox",
                "definition_sha256": "a" * 64,
                "arguments": {"id": {"$value": "document_id"}, "m": {"$value": "mailbox"}},
            }
        },
        {"types": {}},
        {"converted_from_user": []},
        {"scope_path": None},
        {"types": {"team_shared": "personal"}},
    ],
)
def test_load_refuses_a_mailbox_block_that_does_not_hold_together(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        load(json.dumps(_mapping(**change)).encode())


def test_a_listing_names_no_mailbox() -> None:
    raw = _mapping()
    raw["list"] = {
        "tool": "get",
        "definition_sha256": definition_digest(_GET),
        "arguments": {"box": {"$value": "mailbox"}},
        "result": "json_text",
        "items_path": ["items"],
        "id_path": ["id"],
        "complete": False,
        "changed_since": False,
    }
    with pytest.raises(ValueError, match="no mailbox"):
        load(json.dumps(raw).encode())


class _Directory:
    """An upstream that answers each mailbox's record, and denies one."""

    def __init__(self) -> None:
        self.records = {
            SHARED: {"kind": "team_shared", "was": "person", "reach": "scoped"},
            LIST: {"kind": "room_booking", "reach": "elsewhere"},
        }
        self.calls: list[dict[str, Any]] = []

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return [_GET, _MAILBOX]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        self.calls.append(arguments)
        record = self.records.get(arguments["address"])
        if record is None:
            return ToolResult(None, ["Forbidden: not yours"], True)
        return ToolResult(None, [json.dumps(record)], False)


async def test_the_reader_reports_each_mailbox_named_once_in_order() -> None:
    upstream = _Directory()
    mapping = load(json.dumps(_mapping()).encode())
    reader = mcp_reader(mapping, upstream, items=["x"], scope="")
    found = await reader.mailbox_evidence(deadline=asyncio.get_running_loop().time() + 30)
    assert found == [
        {
            "address": SHARED,
            "type": "shared",
            "converted_from": "user",
            "credential_scope": "mailboxes",
        },
        # A value no table names reads as unreported.
        {"address": LIST, "type": "", "converted_from": "", "credential_scope": ""},
        # A read that fails keeps what the server holds.
        {"address": USER, "failed": True},
    ]
    assert [c["address"] for c in upstream.calls] == [SHARED, LIST, USER]


async def test_a_mailbox_tool_the_server_does_not_advertise_fails_the_reader() -> None:
    upstream = _Directory()

    async def only_get(*, deadline: float) -> list[ToolDefinition]:
        return [_GET]

    upstream.list_tools = only_get  # type: ignore[method-assign]
    mapping = load(json.dumps(_mapping()).encode())
    reader = mcp_reader(mapping, upstream, items=["x"], scope="")
    with pytest.raises(ReaderError):
        await reader.mailbox_evidence(deadline=asyncio.get_running_loop().time() + 30)


# ---- the turn ----


class _MailLoom(Loom):
    """A server whose claim names the source's mailboxes."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.mailboxes: list[dict[str, str]] | None = None

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Any = ()
    ) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        if self.mailboxes is not None and "source" in answer:
            answer["source"]["mailboxes"] = self.mailboxes
        return answer


_REPORT = [{"address": SHARED, "type": "shared", "converted_from": "", "credential_scope": ""}]


class _MailPages(Pages):
    """A pages reader that reports a mailbox's evidence."""

    async def mailbox_evidence(self, *, deadline: float) -> list[dict[str, Any]]:
        return list(_REPORT)


async def _turn(tmp_path: Path, loom: _MailLoom, reader: type[Pages]) -> None:
    token = tmp_path / "upstream-token"
    token.write_text("a-token")
    profile = parse_profile(
        json.dumps(
            {
                "reader": "pages",
                "documents": {"a": "text a"},
                "origin": "https://wiki.example.com",
                "credential_file": str(token),
            }
        ).encode()
    )
    backend = ServiceBackend([profile], readers={"pages": reader})
    loom.digest = profile.digest
    try:
        report = await run_turn(
            loom,
            backend,
            readers=[loom.reader],
            digests=[profile.digest],
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
            sleep=asyncio.sleep,
        )
    finally:
        await backend.aclose()
    assert report.outcome == "done"


@pytest.mark.parametrize(
    ("features", "mailboxes", "reader", "sent"),
    [
        ([sync.MAIL_SOURCES], [{"address": SHARED, "withheld": ""}], _MailPages, _REPORT),
        # A reader that cannot read evidence sends none, so every mailbox stays pending
        # rather than unmapped by a mapping it does not have.
        ([sync.MAIL_SOURCES], [{"address": SHARED, "withheld": ""}], Pages, None),
        # An older server, and a source that names no mailbox, are sent none.
        ([], [{"address": SHARED, "withheld": ""}], _MailPages, None),
        ([sync.MAIL_SOURCES], None, _MailPages, None),
    ],
)
async def test_the_last_commit_carries_the_evidence_to_a_server_that_reads_it(
    tmp_path: Path,
    features: list[str],
    mailboxes: list[dict[str, str]] | None,
    reader: type[Pages],
    sent: list[dict[str, Any]] | None,
) -> None:
    loom = _MailLoom()
    loom.features, loom.mailboxes = features, mailboxes
    await _turn(tmp_path, loom, reader)
    *earlier, last = loom.sent("commit")
    assert not any("mailbox_evidence" in commit for commit in earlier)
    assert last.get("mailbox_evidence") == sent
    _COMMIT.validate({**last, "org": "acme"})


class _UnavailablePages(Pages):
    """A pages reader whose evidence read fails for every mailbox at once."""

    async def mailbox_evidence(self, *, deadline: float) -> list[dict[str, Any]]:
        raise ReaderError("upstream_unavailable")


async def test_an_evidence_read_that_fails_whole_ends_the_turn_with_its_error(
    tmp_path: Path,
) -> None:
    """Fails when the turn reads documents after the evidence read failed whole, or when
    its last commit carries evidence, which would replace what the server holds."""
    loom = _MailLoom()
    loom.features, loom.mailboxes = [sync.MAIL_SOURCES], [{"address": SHARED, "withheld": ""}]
    await _turn(tmp_path, loom, _UnavailablePages)
    assert loom.sent("put") == []
    (last,) = loom.sent("commit")
    assert last["error"] == "upstream_unavailable" and "mailbox_evidence" not in last
