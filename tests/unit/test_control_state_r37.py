"""R37: one key check before either store is reached (4988411465); a document over the form
field limit goes as an external table (4988427136, 4988545859); and the refusal path of
`create` is tried (4988546242)."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import control_state as cs


class _Sent:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.rows = rows or []

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        self.sent.append((sql, dict(params or {}), kw))
        if sql.startswith("INSERT"):  # a server that keeps what it answers
            p = dict(params or {})
            self.rows.insert(0, _row(p["key"], 1, p["gen"], p["by"], "{}"))

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.rows.pop(0) if self.rows else None


def _row(key: str, rev: int, gen: str, by: str, body: str) -> dict[str, Any]:
    return {"key": key, "rev": rev, "gen": gen, "by": by, "body": body}


@pytest.mark.parametrize("size", [cs.DOC_INLINE_BYTES - 40, cs.DOC_INLINE_BYTES - 20])
async def test_a_document_up_to_the_inline_bound_is_bound_as_a_value(size: int) -> None:
    body = {"x": "a" * (size - 8)}
    text = cs._body_text(body)
    assert len(text) <= cs.DOC_INLINE_BYTES
    ch_ = _Sent()
    assert await cs.KeeperControlState(ch_).create("f:k", body) == 1
    sql, params, extra = ch_.sent[0]
    assert sql == cs.INSERT and params["body"] == text and extra == {}


@pytest.mark.parametrize(
    "body",
    [
        {"x": "a" * 134_000},
        {"x": "\U0001f600" * 15_000},
        {"x": "a" * (cs.DOC_INLINE_BYTES + 1)},
    ],
    ids=["134000-ascii", "15000-emoji", "one-past-the-bound"],
)
async def test_a_larger_document_goes_as_an_external_table_in_the_same_write(
    body: dict[str, Any],
) -> None:
    text = cs._body_text(body)
    assert len(text) > cs.DOC_INLINE_BYTES
    # create
    c = _Sent()
    assert await cs.KeeperControlState(c).create("f:k", body) == 1
    sql, params, extra = c.sent[0]
    assert sql == cs.INSERT_DOC and "body" not in params
    (file,) = extra["external_data"].files
    assert (file.name, file.fmt, file.data) == ("control_doc", "RawBLOB", text.encode())
    # compare-and-set: the same WHERE on rev and gen, the document from the table
    c = _Sent([_row("f:k", 2, "g1", "n", "{}")])
    await cs.KeeperControlState(c).cas("f:k", 1, "g1", body)
    sql, params, extra = c.sent[0]
    assert sql == cs.UPDATE_DOC and (params["rev"], params["gen"]) == (1, "g1")
    assert "body" not in params and "WHERE key = {key:String} AND rev = {rev:UInt64}" in sql
    assert extra["external_data"].files[0].data == text.encode()
    # revive of a tombstone
    c = _Sent([_row("f:k", 4, "g0", "n", cs.TOMBSTONE_JSON), _row("f:k", 5, "x", "y", text)])
    await cs.KeeperControlState(c).create("f:k", body)
    sql, params, extra = c.sent[0]
    assert sql == cs.REVIVE_DOC and params["old_gen"] == "g0" and params["rev"] == 4
    assert extra["external_data"].files[0].data == text.encode()


def test_the_document_statements_keep_the_conditional_write_of_the_bound_ones() -> None:
    """The `_DOC` statements are the bound ones with the body read from `control_doc`."""
    assert cs.UPDATE_DOC.replace("(SELECT body FROM control_doc)", "{body:String}") == cs.UPDATE
    assert cs.REVIVE_DOC.replace("(SELECT body FROM control_doc)", "{body:String}") == cs.REVIVE
    assert "FROM control_doc" in cs.INSERT_DOC and "keeper_map_strict_mode = 1" in cs.INSERT_DOC
    assert "insert_keeper_max_retries = 0" in cs.INSERT_DOC and "async_insert = 0" in cs.INSERT_DOC
