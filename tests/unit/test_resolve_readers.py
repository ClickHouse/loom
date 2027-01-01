"""Many readers resolved from one read of their contact rows
(`reader_identity.resolve_readers`): each subject is read as the handle that holds its
address and takes every row of that handle, found by lookup, so the work grows with the
rows and the subjects, never with their product; the subjects are bound once, in as many
parts as their array needs form fields."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import alias_rows, reader_identity
from server.core import ch_params, pg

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
    """The store's accounts and verified aliases (rows with no namespace), read as the
    statement reads them for its bound subjects: the accounts whose handle or email is one
    of them or whose handle one of their addresses is read as (an account's owner, an
    alias's person at it), and the aliases of those handles and at those addresses."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.params: list[dict[str, Any]] = []

    @property
    def reads(self) -> int:
        return len(self.params)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.params.append(params)
        subs = set(params["subs"])
        accounts = [r for r in self.rows if r["namespace"]]
        aliases = [r for r in self.rows if not r["namespace"]]
        handles = {r["owner_email"].lower() for r in accounts if r["contact_email"].lower() in subs}
        handles |= {r["owner_email"] for r in aliases if r["contact_email"] in subs}
        keys = subs | handles
        found = [
            r
            for r in accounts
            if r["owner_email"].lower() in keys or r["contact_email"].lower() in subs
        ]
        found += [r for r in aliases if r["owner_email"] in keys or r["contact_email"] in subs]
        return found[: params["cap"]]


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


async def test_an_alias_address_reads_every_account_and_alias_of_its_person() -> None:
    """Fails when an address is read with the rows found at it alone, as `resolve_reader`
    does not: the person's account at another address and their other aliases would be
    missed, and a list naming one of those would not admit them."""
    rows = [
        _account("ada", "ada@example.com"),
        _alias("ada", "ada@old.example"),
        _alias("ada", "ada@older.example"),
        _account("bo", "bo@example.com"),
    ]
    ch = CH(rows)
    got = await reader_identity.resolve_readers(ORG, ["ada@old.example"], ch=ch)
    reader = got["ada@old.example"]
    assert reader is not None and reader.subject == "ada"
    assert reader.emails == {"ada@example.com", "ada@old.example", "ada@older.example"}
    # The subjects are bound once, however often the statement reads them.
    assert [sorted(p) for p in ch.params] == [["cap", "org", "subs"]]


async def test_subjects_past_one_form_field_are_read_in_parts() -> None:
    """Fails when the subjects are bound whole past what one ClickHouse form field carries:
    the read would fail, and every write it decides would be kept."""
    n = 5_000
    subjects = [f"person-{i:05d}@old.{'x' * 24}.example.com" for i in range(n)]
    rows = [_alias(f"p{i}", s) for i, s in enumerate(subjects)]
    ch = CH(rows)
    got = await reader_identity.resolve_readers(ORG, subjects, ch=ch)
    assert ch.reads > 1
    for params in ch.params:
        width = sum(ch_params.rendered_width(s) for s in params["subs"]) + 2
        assert width <= ch_params.FIELD_BYTES
    assert sum(len(p["subs"]) for p in ch.params) == n
    for i in (0, n // 2, n - 1):
        reader = got[subjects[i]]
        assert reader is not None and reader.subject == f"p{i}"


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
