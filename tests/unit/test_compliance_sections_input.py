"""`compliance.export`'s input: the sections a caller selects and the pack's file order,
with `reads` added by `read_rows` alone, the keys it reads past and the ones the stream
route's body refuses, and sizes as the plan and its refusals print them."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args

import pytest
from pydantic import ValidationError as InputError

from server.insights.api.models_compliance import ComplianceExportInput, CompliancePackBody
from server.insights.api.ops_compliance import compliance_export
from server.insights.domain.compliance import SECTIONS, Section, files_of, readable_bytes
from server.transport import arg_check

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
SINCE = datetime(2026, 1, 1, tzinfo=UTC)
WINDOW = {"org": "acme", "since": SINCE.isoformat(), "until": NOW.isoformat()}


def test_the_input_defaults_to_every_section_without_read_rows() -> None:
    sent = ComplianceExportInput(org="acme", since=SINCE, until=NOW)
    every = [
        "audit",
        "reads_summary",
        "erasures",
        "grants",
        "bots",
        "credentials",
        "governance",
        "residency",
        "canaries",
    ]
    assert sent.sections == every and not sent.read_rows
    assert files_of(sent.sections, sent.read_rows) == tuple(every)
    assert files_of(sent.sections, True) == SECTIONS
    twice = ComplianceExportInput(org="acme", since=SINCE, until=NOW, sections=["erasures"] * 2)
    assert twice.sections == ["erasures"]
    # The file order is the pack's, whatever order the caller sent.
    assert files_of(["erasures", "audit"], False) == ("audit", "erasures")


def test_reads_is_no_section_a_caller_names() -> None:
    """The read rows come with `read_rows` alone: one option, not two."""
    assert set(get_args(Section)) == set(SECTIONS) - {"reads"}
    with pytest.raises(InputError):
        ComplianceExportInput(org="acme", since=SINCE, until=NOW, sections=["reads"])
    with pytest.raises(InputError):
        ComplianceExportInput(org="acme", since=SINCE, until=NOW, sections=[])
    with pytest.raises(InputError):
        ComplianceExportInput(org="acme", since=SINCE.replace(tzinfo=None), until=NOW)


def test_the_op_is_served_with_the_keys_a_client_adds_to_every_body() -> None:
    """The op reads past `consumer` and the identity tuple, and a key it does not read is
    named in `ignored_args`, as on every op."""
    # What a client adds to every op's body: `consumer`, and an SDK's identity fields.
    added = {"consumer": "loom-ui", "namespace": "team", "agent": "ana"}
    body = {**WINDOW, **added, "user_id": "-", "session_id": "-"}
    assert ComplianceExportInput.model_validate(body).org == "acme"
    assert arg_check.named_argument_error(compliance_export, body) is None
    assert arg_check.ignored_block(compliance_export, body) == {}
    unread = {**body, "unread": 1}
    assert ComplianceExportInput.model_validate(unread).org == "acme"
    assert arg_check.named_argument_error(compliance_export, unread) is None
    assert arg_check.ignored_block(compliance_export, unread) == {"ignored_args": ["unread"]}


def test_the_stream_routes_body_takes_no_unknown_key() -> None:
    """The route answers no `ignored_args`: a key it would not read is refused by name."""
    assert CompliancePackBody.model_validate({**WINDOW, "read_rows": True}).read_rows
    with pytest.raises(InputError) as refused:
        CompliancePackBody.model_validate({**WINDOW, "unread": 1, "consumer": "loom-ui"})
    named = {e["loc"]: e["type"] for e in refused.value.errors()}
    assert named == {("unread",): "extra_forbidden", ("consumer",): "extra_forbidden"}
    with pytest.raises(InputError) as many:
        CompliancePackBody.model_validate({**WINDOW, **{f"k{i}": i for i in range(40)}})
    assert [e["type"] for e in many.value.errors()] == ["too_many_keys"]


def test_sizes_read_in_binary_units() -> None:
    assert readable_bytes(812) == "812 B"
    assert readable_bytes(812 * 1024) == "812 KiB"
    assert readable_bytes(3 * 1024 * 1024 // 2) == "1.5 MiB"
    assert readable_bytes(2 * 1024**3) == "2.0 GiB"
