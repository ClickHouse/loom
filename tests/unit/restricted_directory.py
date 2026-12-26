"""A namespace directory for unit tests of the gate (`RestrictedDirectory`):

    monkeypatch.setattr(authz, "directory", lambda: RestrictedDirectory())

A case that needs another classification subclasses it and overrides the methods its path
reads.
"""

from __future__ import annotations

from typing import Any

RESTRICTED = "r-secret"


class RestrictedDirectory:
    """`RESTRICTED` is the org's one restricted namespace, and no namespace has a trunk or a
    repository."""

    async def is_restricted(self, org: str, ns: str) -> bool:
        return ns == RESTRICTED

    async def restricted_set(self, org: str) -> frozenset[str]:
        return frozenset({RESTRICTED})

    def config_classification(self, org: str, ns: str) -> str:
        return "restricted" if ns == RESTRICTED else "standard"

    def code_entry(self, org: str, ns: str) -> None:
        return None

    async def trunk_of(self, org: str, namespace: str) -> str:
        return ""  # no branch takes a trunk's readers

    def inheriting_branches(self, org: str, trunks: Any) -> dict[str, tuple[str, ...]]:
        return {}
