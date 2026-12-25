"""The push profile digest the SDKs claim with, and the dashboard assigns push sources with,
is the server's: a claim names the digest, and a source offers its turn only to a claim
that names its own. The feature a session requires of its server is spelled as the server
lists it."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from server.knowledge.app.source_worker_budget import PUSH_CONTRACT
from server.knowledge.domain.assigned_source import PUSH_PROFILE_DIGEST, PUSH_READER

ROOT = Path(__file__).resolve().parents[2]
CLIENT_FILES = (
    "sdk/python/loom/push_session.py",
    "sdk/typescript/src/push-session.ts",
    "frontend/src/lib/knowledgeSources.ts",
)


def _constant(path: str, name: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    found = re.findall(rf'{name}\s*=\s*"([^"]*)"', text)
    assert len(found) == 1, f"{path}: {name} is set once, as a literal"
    return found[0]


def test_the_digest_is_the_contract_name_hashed() -> None:
    assert PUSH_PROFILE_DIGEST == hashlib.sha256(b"loom push contract 1").hexdigest()


def test_each_client_names_the_servers_digest_and_reader() -> None:
    for path in CLIENT_FILES:
        assert _constant(path, "PUSH_PROFILE_DIGEST") == PUSH_PROFILE_DIGEST, path
        assert _constant(path, "PUSH_READER") == PUSH_READER, path


def test_each_sdk_names_the_servers_push_contract_feature() -> None:
    """A session ends its turn unless the claim's `server_features` list this name."""
    for path in ("sdk/python/loom/push_session.py", "sdk/typescript/src/push-session.ts"):
        assert _constant(path, "PUSH_CONTRACT") == PUSH_CONTRACT, path
