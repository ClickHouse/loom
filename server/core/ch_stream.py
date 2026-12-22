"""A ClickHouse SELECT's rows read off one streamed response, for a table read whole: it is
read once, never paged and never held. Rows that hold a vector are read as numpy records
(`fixed_rows`), so no value of a vector becomes a Python float."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Sequence
from typing import Any, Final

import numpy as np

_STREAM_SETTINGS = {
    "max_execution_time": 0,
    # UTC with its zone: a plain DateTime would read in the source server's time zone.
    "date_time_output_format": "iso",
    "output_format_json_quote_64bit_integers": 0,
    "output_format_json_named_tuples_as_objects": 0,
}


async def stream_rows(
    ch: Any, sql: str, params: dict[str, Any], *, settings: dict[str, Any] | None = None
) -> AsyncGenerator[dict[str, Any], None]:
    """A SELECT's rows one at a time off one streamed JSONEachRow response: a table of
    millions of rows is read once, never paged and never held, with no time limit. A
    short keyed lookup takes `ch.query_all` and its limits instead."""
    buf = bytearray()
    async with ch.raw_stream(
        f"{sql}\nFORMAT JSONEachRow", params, settings={**_STREAM_SETTINGS, **(settings or {})}
    ) as stream:
        async for chunk in stream:
            buf += chunk
            start = 0
            while (end := buf.find(b"\n", start)) >= 0:
                if end > start:
                    yield json.loads(buf[start:end])
                start = end + 1
            del buf[:start]
    if buf.strip():
        yield json.loads(buf)


# The numpy type `vector_layout` reads an `Array(Float32)` column as.
VECTOR: Final = "vector"


def _varint(n: int) -> bytes:
    """`n` as RowBinary writes an array's length: LEB128, 7 bits a byte, low first."""
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def vector_layout(columns: Sequence[tuple[str, str]], dim: int) -> np.dtype:
    """The RowBinary row of `columns`, each (name, numpy type), as a numpy record type:
    a column of type VECTOR is an `Array(Float32)` of `dim` values, its length (field
    `<name>_len`) then its values (`<name>`), little-endian and packed."""
    fields: list[tuple[str, str, tuple[int, ...]]] = []
    for name, kind in columns:
        if kind == VECTOR:
            fields += [(f"{name}_len", "u1", (len(_varint(dim)),)), (name, "<f4", (dim,))]
        else:
            fields.append((name, kind, ()))
    return np.dtype(fields)


async def fixed_rows(
    ch: Any,
    sql: str,
    params: dict[str, Any],
    layout: np.dtype,
    *,
    settings: dict[str, Any] | None = None,
) -> AsyncGenerator[np.ndarray, None]:
    """A SELECT's rows off one streamed RowBinary response, as arrays of `layout`
    (`vector_layout`): each holds the rows one chunk of the response completed, so the
    process holds a chunk and the rows the caller keeps. Raises ValueError when a
    vector's length is not the layout's, which leaves the rows after it unreadable, or
    when the response ends inside a row."""
    names = layout.names or ()
    lengths = {
        name: np.frombuffer(_varint(layout[name].shape[0]), dtype=np.uint8)
        for name in names
        if f"{name}_len" in names
    }
    width = layout.itemsize
    buf = bytearray()
    async with ch.raw_stream(f"{sql}\nFORMAT RowBinary", params, settings=settings) as stream:
        async for chunk in stream:
            buf += chunk
            whole = len(buf) // width
            if not whole:
                continue
            rows = np.frombuffer(buf, dtype=layout, count=whole).copy()
            del buf[: whole * width]
            for name, length in lengths.items():
                if not (rows[f"{name}_len"] == length).all():
                    raise ValueError(f"a {name} of another length than {layout[name].shape[0]}")
            yield rows
    if buf:
        raise ValueError("the response ended inside a row")
