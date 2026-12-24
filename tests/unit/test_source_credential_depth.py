"""Source credential parsers refuse JSON nested past the decoder depth limit."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import gdrive, linear, recording, slack
from server.knowledge.domain.kinds import github


def _force_recursion_error(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """Force json.loads to raise RecursionError as Python does past its C stack depth."""

    def too_deep(_raw: str) -> Any:
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON object")

    monkeypatch.setattr(module, "json", SimpleNamespace(loads=too_deep, dumps=json.dumps))


def test_github_parse_credential_refuses_deep_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_recursion_error(monkeypatch, github)
    with pytest.raises(ValueError, match="GitHub App"):
        github.parse_credential("{}")


def test_gdrive_parse_service_account_refuses_deep_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_recursion_error(monkeypatch, gdrive)
    with pytest.raises(gdrive.CredentialRefused, match="service account JSON key"):
        gdrive.parse_service_account("{}")


def test_linear_client_credentials_returns_none_for_deep_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_recursion_error(monkeypatch, linear)
    assert linear.client_credentials("{}") is None


def test_recording_credential_refuses_deep_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_recursion_error(monkeypatch, recording)
    with pytest.raises(recording.CredentialRefused, match="the credential is not x"):
        recording._credential("{}", ("account_id",), "x")


def test_slack_parse_credential_refuses_deep_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_recursion_error(monkeypatch, slack)
    with pytest.raises(slack.TokenRefused, match="not a bot token"):
        slack.parse_credential("{}")


@pytest.mark.parametrize("payload", ['{"a":' * 10000, "[" * 10000])
def test_credential_parsers_refuse_deeply_nested_payloads(payload: str) -> None:
    with pytest.raises(ValueError, match="GitHub App"):
        github.parse_credential(payload)
    with pytest.raises(gdrive.CredentialRefused):
        gdrive.parse_service_account(payload)
    assert linear.client_credentials(payload) is None
    with pytest.raises(recording.CredentialRefused):
        recording._credential(payload, ("account_id",), "x")
    with pytest.raises(slack.TokenRefused):
        slack.parse_credential(payload)
