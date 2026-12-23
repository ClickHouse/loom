"""`compliance.export`'s input: the sections a caller selects and the pack's file order,
with `reads` added by `read_rows` alone, and sizes as the plan and its refusals print them."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args

import pytest
from pydantic import ValidationError as InputError

from server.insights.api.models_compliance import ComplianceExportInput
from server.insights.domain.compliance import SECTIONS, Section, files_of, readable_bytes

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
SINCE = datetime(2026, 1, 1, tzinfo=UTC)


def test_the_input_defaults_to_every_section_without_read_rows() -> None:
    sent = ComplianceExportInput(org="acme", since=SINCE, until=NOW)
    every = ["audit", "reads_summary", "erasures", "canaries"]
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


def test_sizes_read_in_binary_units() -> None:
    assert readable_bytes(812) == "812 B"
    assert readable_bytes(812 * 1024) == "812 KiB"
    assert readable_bytes(3 * 1024 * 1024 // 2) == "1.5 MiB"
    assert readable_bytes(2 * 1024**3) == "2.0 GiB"
