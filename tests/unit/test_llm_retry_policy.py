"""One retry policy for every HTTP provider client (LLM and embedding); what that
policy, or the client's own deadline, could not clear is raised as
ProviderUnavailableError, the outage the LLM fallback hands over on."""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from server.clients import _retry
from server.core.errors import ProviderUnavailableError
from server.llm.fallback import hands_over


def _status(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.example/v1")
    return httpx.HTTPStatusError(str(code), request=req, response=httpx.Response(code, request=req))


def _raised(exc: BaseException) -> BaseException:
    """What a provider client raises when its last try fails with `exc`."""
    with (
        pytest.raises((ProviderUnavailableError, type(exc))) as caught,
        _retry.unavailable_after_retries("openai", "gpt-4o-mini"),
    ):
        raise exc
    return caught.value


@pytest.mark.parametrize(
    ("code", "retried"),
    [
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (408, True),
        (409, True),
        (413, False),
        (422, False),
        (425, True),
        (429, True),
        (500, True),
        (501, False),
        (502, True),
        (503, True),
        (504, True),
        (529, True),
    ],
)
def test_one_status_table_for_llm_and_embedding(code: int, retried: bool) -> None:
    assert _retry.is_retryable(_status(code)) is retried
    # What the retries gave up on, and only that, is raised as an outage.
    assert isinstance(_raised(_status(code)), ProviderUnavailableError) is retried


def test_a_timeout_hands_over_without_being_a_retry_trigger() -> None:
    assert hands_over(_raised(TimeoutError())) and not _retry.is_retryable(TimeoutError())
    assert _retry.is_retryable(httpx.ReadTimeout("t"))
    assert _retry.is_retryable(httpx.ConnectError("down"))
    assert not _retry.is_retryable(ValueError("x"))


def test_the_providers_run_the_shared_policy() -> None:
    from server.llm import _retry as llm_retry
    from server.llm import anthropic, openai, vertex

    assert anthropic.retrying is llm_retry.retrying and openai.retrying is llm_retry.retrying
    assert vertex.retrying is llm_retry.retrying


def test_every_provider_call_site_names_its_upstream() -> None:
    """Retries are shared out per provider, so each retry loop names the one it calls."""
    root = Path(__file__).resolve().parents[2] / "server"
    sites: list[str] = []
    paths = (*root.glob("llm/*.py"), *root.glob("embedding/*.py"), root / "clients/bedrock.py")
    for path in sorted(paths):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            if (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) == "retrying":
                sites.append(f"{path.name}:{node.lineno}")
                named = node.args or any(k.arg == "upstream" for k in node.keywords)
                assert named, f"{path.name}:{node.lineno} retries without naming its upstream"
    assert len(sites) >= 9, sites
