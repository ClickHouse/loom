"""The keys a knowledge row holds of its names under the Postgres authority, in its
`person_keys` column: loom.knowledge_reports (`reports.row_person_keys`) and
loom.corrections (`corrections.row_person_keys`) store them, and a user erasure looks the
user's spellings up through them. No I/O here.
"""

from __future__ import annotations

from collections.abc import Iterable


def person_keys(org: str, names: Iterable[str]) -> list[str]:
    """'<org>/<name>' for each of `names` lower-cased, '' and '-' left out, each once and
    sorted: the keys a row holds of its names, and those a user erasure looks up of the
    user's spellings. Folded with Python's lower(), as the erasure folds a name:
    Postgres's lower() folds ASCII only under COLLATE "C". The org in each key keeps a
    lookup to the org's rows."""
    return sorted({f"{org}/{name.lower()}" for name in names if name not in ("", "-")})
