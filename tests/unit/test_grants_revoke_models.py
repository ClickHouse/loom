"""The wire of `grants.revoke`'s dry run: off unless asked, an empty report by default,
and kept in the op's audit subject, so the audit log tells a preview from a revoke."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.identity.api.models_grants import (
    GrantsRevokeInput,
    GrantsRevokeOutput,
    WithheldTarget,
)
from server.observability.audit import input_subject


def test_a_revoke_is_no_dry_run_unless_asked() -> None:
    assert GrantsRevokeInput(org="acme", namespace="n", subject="everyone").dry_run is False


def test_the_reply_reports_nothing_by_default() -> None:
    out = GrantsRevokeOutput(revoked=False)
    assert (out.dry_run, out.withheld, out.withheld_truncated) == (False, [], False)


def test_the_audit_subject_keeps_the_dry_run() -> None:
    subject = input_subject(
        GrantsRevokeInput(org="acme", namespace="n", subject="everyone", dry_run=True)
    )
    assert subject["dry_run"] is True


def test_a_withheld_count_is_never_negative() -> None:
    with pytest.raises(ValidationError):
        WithheldTarget(namespace="t", rows=-1)
