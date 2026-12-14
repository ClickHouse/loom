"""A `loom login` session for a unit test of a client command: a credentials file under
the test's own home, never the machine's, and a server that knows which token is live."""

from __future__ import annotations

import base64
import io
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from server.cli import _client

# What outranks a stored session, or names another one.
_LOOM_ENV = (
    "LOOM_BASE_URL",
    "LOOM_API_KEY",
    "LOOM_API_KEY_FILE",
    "LOOM_CONFIG_FILE",
    "LOOM_PROFILE",
    "LOOM_CLIENT_ID",
    "LOOM_WORKLOAD_TOKEN",
    "LOOM_WORKLOAD_TOKEN_FILE",
)


def empty_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A person's machine with nothing on it: an empty home, no Loom variable, no stored
    session and none remembered by this process. Teardown forgets what the test took."""
    from loom import credentials

    for name in _LOOM_ENV:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".loom").mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(credentials, "CREDENTIALS_FILE", tmp_path / ".loom" / "credentials")
    monkeypatch.setattr(_client, "_session", None)
    return tmp_path


def sign_in(home: Path, **sessions: tuple[str, str]) -> None:
    """Store one session per profile: (the server it signed in to, its access token)."""
    profiles = {
        name: {
            "server": server,
            "session": f"sign-in-{name}",
            "marked": True,
            "access_token": token,
            "refresh_token": f"refresh-{name}",
            "expires_at": int(time.time()) + 3600,
        }
        for name, (server, token) in sessions.items()
    }
    (home / ".loom" / "credentials").write_text(json.dumps({"profiles": profiles}))


def jwt(claims: dict[str, Any]) -> str:
    """An unsigned token whose payload is `claims`, as `jwt_claims` reads it."""
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{seg}.sig"


def refreshes(monkeypatch: pytest.MonkeyPatch, answer: Any = "T2") -> list[dict[str, Any]]:
    """Replace the SDK's refresh of a refused token: each call is recorded and answers
    `answer`, or raises it. A read of the stored token stays the SDK's."""
    from loom import credentials

    real = credentials.access_token
    calls: list[dict[str, Any]] = []

    def access_token(
        profile: str | None = None, *, refused: str = "", server: str | None = None
    ) -> str:
        if not refused:
            return real(profile, server=server)
        calls.append({"profile": profile, "refused": refused, "server": server})
        if isinstance(answer, BaseException):
            raise answer
        return str(answer)

    monkeypatch.setattr(credentials, "access_token", access_token)
    return calls


def bearer_server(
    monkeypatch: pytest.MonkeyPatch, accepts: set[str], answer: bytes = b'{"ok": true}'
) -> list[tuple[str, str]]:
    """A server behind `urllib` that answers 200 with `answer` to a bearer in `accepts`
    and 401 to any other; every request's (URL, bearer) is returned."""
    seen: list[tuple[str, str]] = []

    def urlopen(req: urllib.request.Request, timeout: float = 0) -> Any:
        bearer = (req.get_header("Authorization") or "").removeprefix("Bearer ")
        seen.append((req.full_url, bearer))
        if bearer not in accepts:
            body = io.BytesIO(b'{"detail": {"code": "AUTH_INVALID", "message": "expired"}}')
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, body)  # type: ignore[arg-type]
        reply = io.BytesIO(answer)
        reply.status = 200  # type: ignore[attr-defined]
        return reply

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return seen
