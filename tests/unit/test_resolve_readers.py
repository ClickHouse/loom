"""Many readers resolved from one read of their contact rows
(`reader_identity.resolve_readers`): each subject is read as the handle that holds its
address and takes its own rows, found by lookup, so the work grows with the rows and the
subjects, never with their product."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import alias_rows, reader_identity
from server.core import pg

ORG = "acme"


def _account(owner: str, address: str, namespace: str = "") -> dict[str, Any]:
    return {
        "namespace": namespace or f"ns-{owner}-{address}",
        "owner_email": owner,
        "contact_email": address,
        "password_hash": "x",
        "hosted_domain": "",
        "issuer": "",
    }


def _alias(person: str, address: str) -> dict[str, Any]:
    return {**_account(person, address), "namespace": ""}


class CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.reads = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.reads += 1
        return self.rows


@pytest.fixture(autouse=True)
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def admitted(org: str, pairs: Any, ch: Any) -> dict[tuple[str, str], str]:
        return {p: p[0] for p in pairs if not p[1].startswith("untied")}

    monkeypatch.setattr(alias_rows, "admitted", admitted)


async def test_each_subject_takes_its_own_rows() -> None:
    rows = [
        _account("ada", "ada@example.com"),
        _alias("ada", "ada@old.example"),
        _alias("ada", "untied@example.com"),
        _account("bo@example.com", "bo@example.com"),
        # Two handles hold one address: a subject at it is read as itself.
        _account("cy", "shared@example.com"),
        _account("dee", "shared@example.com"),
    ]
    got = await reader_identity.resolve_readers(
        ORG, ["ADA@old.example", "ada", "bo@example.com", "shared@example.com"], ch=CH(rows)
    )
    for subject in ("ADA@old.example", "ada"):
        reader = got[subject]
        assert reader is not None and reader.subject == "ada"
        assert reader.emails == {"ada@example.com", "ada@old.example"}
    bo = got["bo@example.com"]
    assert bo is not None and bo.emails == {"bo@example.com"}
    # Another person's rows at the address: not one reader.
    assert got["shared@example.com"] is None


async def test_many_subjects_resolve_from_one_read() -> None:
    n = 3_000
    rows = [_account(f"p{i}", f"p{i}@example.com") for i in range(n)]
    rows += [_alias(f"p{i}", f"p{i}@old.example") for i in range(n)]
    ch = CH(rows)
    subjects = [f"p{i}@old.example" for i in range(n)]
    got = await reader_identity.resolve_readers(ORG, subjects, ch=ch)
    assert ch.reads == 1
    for i in (0, n // 2, n - 1):
        reader = got[f"p{i}@old.example"]
        assert reader is not None and reader.subject == f"p{i}"
        assert reader.emails == {f"p{i}@example.com", f"p{i}@old.example"}


async def test_a_subject_past_its_row_bound_is_not_resolved() -> None:
    bound = reader_identity._ROWS_MAX
    rows = [_account("ada", f"a{i}@example.com") for i in range(bound + 1)]
    rows.append(_account("bo", "bo@example.com"))
    got = await reader_identity.resolve_readers(ORG, ["ada", "bo"], ch=CH(rows))
    assert got["ada"] is None and got["bo"] is not None
