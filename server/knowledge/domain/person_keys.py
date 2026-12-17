"""The `person_keys` column of loom.knowledge_reports and loom.corrections; no I/O."""

from __future__ import annotations

from collections.abc import Iterable


def person_keys(org: str, names: Iterable[str]) -> list[str]:
    """'<org>/<name>' for each of `names` lower-cased, '' and '-' left out, each once and
    sorted. Folded with Python's lower(), as the erasure folds a name: Postgres's lower()
    folds ASCII only under COLLATE "C". Each key carries the org because a GIN index cannot
    lead with `org`."""
    return sorted({f"{org}/{name.lower()}" for name in names if name not in ("", "-")})
