"""The `loom` command line names a refusal for a person's consent without its link: the
link is that person's alone, so neither standard error nor the `--json` output of a
refused call carries it (`loom.cli_output`)."""

from __future__ import annotations

import argparse
import json

import pytest
from loom import cli_output
from loom.errors import AuthInvalid, DelegationRequired

LINK = "https://loom.example/consent/abc"


def test_a_consent_refusal_is_reported_with_its_line_and_without_its_link(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refused = DelegationRequired("the person must consent again", consent_link=LINK)
    refused.detail["next_step"] = f"Show {LINK} to the person the call acts for."
    cli_output.report("memory get", refused, argparse.Namespace())
    out = capsys.readouterr()
    assert cli_output.DELEGATION_LINE in out.err
    assert "next:" not in out.err
    assert LINK not in out.err + out.out


def test_a_refused_call_prints_its_json_without_the_link(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refused = AuthInvalid("the person must consent again")
    refused.detail = {
        "code": "AUTH_INVALID",
        "message": "the person must consent again",
        "reason": "delegation_required",
        "consent_link": LINK,
    }
    code = cli_output.refused_call(
        "loom memory get", "memory.get", refused, what="read", json_out=True
    )
    out = capsys.readouterr()
    assert code == 1
    assert json.loads(out.out) == {
        "code": "AUTH_INVALID",
        "message": "the person must consent again",
        "reason": "delegation_required",
    }
    assert LINK not in out.err
