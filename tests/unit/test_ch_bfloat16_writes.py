"""An insert's BFloat16 values are written with numpy, to the bytes the driver's own writer
writes (`server.core.ch._encode_bfloat16_with_numpy`)."""

from __future__ import annotations

import inspect
import random
import struct
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from typing import Any

import clickhouse_connect.datatypes.numeric
import numpy as np
import pytest
from clickhouse_connect.datatypes.numeric import BFloat16
from clickhouse_connect.datatypes.registry import get_from_name

from server.core import ch
from server.core.vectors import placeholders

_ROOT = Path(__file__).parents[2]

# Signed zeros, the smallest subnormal, the smallest normal, Float32's largest, and values
# whose low 16 bits a rounding writer would carry into the upper ones (1.0078123807907104
# is 0x3F80FFFF as Float32).
EDGES = [
    0.0,
    -0.0,
    1.0,
    -1.0,
    0.1,
    1 / 3,
    1.401298464324817e-45,
    -1.401298464324817e-45,
    1.1754943508222875e-38,
    3.4028234663852886e38,
    -3.4028234663852886e38,
    1.0078123807907104,
    65504.0,
    -(2.0**-130),
]
# A vector of the widest model's width (text-embedding-3-large, gemini-embedding-001).
_RANDOM = random.Random(3)
WIDE = [_RANDOM.gauss(0.0, 0.02) for _ in range(3072)]
# The rows the stores' round trips write (tests/integration/test_ch_bfloat16_insert_live_ch.py,
# tests/unit/test_chdb.py).
ROUND_TRIP = [EDGES, [], EDGES[::-1], [], WIDE]

# The midpoint between Float32's 0x3F80FFFF and 0x3F810000.
_LONG = (
    np.longdouble(1) + np.longdouble(2**16 - 1) * np.longdouble(2) ** -23 + np.longdouble(2) ** -24
)

_FLOATS: dict[str, list[list[Any]]] = {
    "edges": [EDGES],
    "empty rows around full ones": [[], EDGES, [], [], EDGES[::-1], []],
    "only empty rows": [[], [], []],
    "widest": [WIDE, WIDE[::-1]],
    "round trip": ROUND_TRIP,
    "placeholder": [placeholders.placeholder(3072)],
    "ints and bools among floats": [[0.5, 2, True, -3, False]],
    "numpy float32": [list(np.array([0.1, -0.2, 3e-39, 1.5], dtype=np.float32))],
    "numpy float64": [list(np.array([0.1, -0.2, 1e-300]))],
    # Just under the midpoint above 0x3F80FFFF: the driver rounds it to a double first,
    # which lands on the midpoint and then rounds up, across the upper 16 bits.
    "long double": [[_LONG - np.longdouble(2) ** -60, 0.5]],
}

# A float64 NaN with the quiet bit clear: numpy's cast to Float32 sets the invalid flag.
_SIGNALLING_NAN = struct.unpack("<d", struct.pack("<Q", 0x7FF0000000000001))[0]

_OTHERS: dict[str, tuple[str, list[list[Any]]]] = {
    "None first": ("Array(BFloat16)", [[None, 1.0]]),
    "None inside": ("Array(BFloat16)", [[1.0, None]]),
    "str first": ("Array(BFloat16)", [["1.5", 1.0]]),
    "str inside": ("Array(BFloat16)", [[1.0, "1.5"]]),
    "NaN": ("Array(BFloat16)", [[1.0, float("nan")]]),
    "signalling NaN": ("Array(BFloat16)", [[1.0, _SIGNALLING_NAN]]),
    "infinities": ("Array(BFloat16)", [[float("inf"), -float("inf")]]),
    "past Float32": ("Array(BFloat16)", [[1.0, 3.5e38]]),
    "rounds to infinity": ("Array(BFloat16)", [[3.4028235677973366e38]]),
    "int past float": ("Array(BFloat16)", [[1.0, 10**400]]),
    "ints only": ("Array(BFloat16)", [[1, 2, 3]]),
    "bools only": ("Array(BFloat16)", [[True, False]]),
    "Decimal": ("Array(BFloat16)", [[Decimal("1.5")]]),
    "nullable": ("Array(Nullable(BFloat16))", [[1.0, None, 0.5]]),
}


class _Context:
    column_name = "v"


def _written(
    rows: Sequence[Sequence[Any]],
    writer: Callable[..., None] | None = None,
    type_name: str = "Array(BFloat16)",
) -> bytes | tuple[str, str]:
    """The Native bytes of `rows` as a column of `type_name`, written with `writer` in
    place of the installed BFloat16 writer; or the exception's type and message."""
    installed = BFloat16._write_column_binary
    if writer is not None:
        BFloat16._write_column_binary = writer  # type: ignore[method-assign]
    try:
        dest = bytearray()
        get_from_name(type_name).write_column(rows, dest, _Context())
        return bytes(dest)
    except Exception as e:  # noqa: BLE001 — the outcome compared is the exception itself
        return type(e).__name__, str(e)
    finally:
        BFloat16._write_column_binary = installed  # type: ignore[method-assign]


def bfloat16_bits(x: float) -> int:
    """The 16 bits stored for `x`: its Float32 cut to its upper 16 bits."""
    return int(struct.unpack("<I", struct.pack("<f", x))[0] >> 16)


def stored_bits(rows: Sequence[Sequence[float]]) -> list[list[int]]:
    """Each row's stored values as Float32 bits, as
    `arrayMap(x -> reinterpretAsUInt32(toFloat32(x)), v)` reads them."""
    return [[bfloat16_bits(x) << 16 for x in row] for row in rows]


def _reference(rows: Sequence[Sequence[float]]) -> bytes:
    """Each row's end offset as UInt64, then each value's 16 stored bits."""
    out = bytearray()
    end = 0
    for row in rows:
        end += len(row)
        out += struct.pack("<Q", end)
    for row in rows:
        for x in row:
            out += struct.pack("<H", bfloat16_bits(x))
    return bytes(out)


def _driver_writer() -> Callable[..., None]:
    return inspect.unwrap(BFloat16._write_column_binary)


def test_the_numpy_writer_is_for_the_locked_driver_release() -> None:
    # On another release, delete `_encode_bfloat16_with_numpy` if the driver encodes a
    # BFloat16 column without a Python loop. If not, check that it still cuts each value's
    # Float32 to its upper 16 bits, that `Array` still flattens its rows into one column
    # before the element writer, and the signature below, then add the release to
    # `_BFLOAT16_DRIVERS`.
    upgrade = "another clickhouse-connect release: see this test's checklist"
    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    locked = next(p["version"] for p in lock["package"] if p["name"] == "clickhouse-connect")
    assert locked in ch._BFLOAT16_DRIVERS, upgrade
    assert version("clickhouse-connect") in ch._BFLOAT16_DRIVERS, upgrade
    own = _driver_writer()
    assert own is not BFloat16._write_column_binary
    assert list(inspect.signature(own).parameters) == ["self", "column", "dest", "ctx"], upgrade


# The cases below turn warnings into errors, so a numpy warning shows as an outcome the
# driver's writer does not have.
@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("rows", _FLOATS.values(), ids=_FLOATS.keys())
def test_a_column_of_floats_is_written_as_the_driver_writes_it(rows: list[list[Any]]) -> None:
    written = _written(rows)
    assert written == _written(rows, _driver_writer())
    assert written == _reference(rows)


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize(("type_name", "rows"), _OTHERS.values(), ids=_OTHERS.keys())
def test_any_other_column_is_left_to_the_driver(type_name: str, rows: list[list[Any]]) -> None:
    own = _driver_writer()
    assert _written(rows, type_name=type_name) == _written(rows, own, type_name)
    calls = []

    def spy(self: Any, column: Sequence[Any], dest: bytearray, ctx: Any) -> None:
        calls.append(list(column))
        own(self, column, dest, ctx)

    _written(rows, ch._numpy_bfloat16(spy), type_name)
    assert len(calls) == 1


class _CountingStruct:
    """The `struct` module, counting its `pack` calls."""

    def __init__(self) -> None:
        self.packs = 0

    def pack(self, fmt: str, *values: Any) -> bytes:
        self.packs += 1
        return struct.pack(fmt, *values)

    def __getattr__(self, name: str) -> Any:
        return getattr(struct, name)


def test_a_column_of_floats_is_packed_with_no_struct_call_a_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counting = _CountingStruct()
    monkeypatch.setattr(clickhouse_connect.datatypes.numeric, "struct", counting)
    rows = [WIDE] * 1000
    written = _written(rows)
    assert counting.packs == 0
    assert len(written) == 1000 * 8 + 1000 * 3072 * 2


def test_another_driver_release_keeps_the_driver_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    own = _driver_writer()
    monkeypatch.setattr(BFloat16, "_write_column_binary", own)
    monkeypatch.setattr(ch, "_DRIVER_RELEASE", "1.15.0")
    ch._encode_bfloat16_with_numpy()
    assert BFloat16._write_column_binary is own
    monkeypatch.setattr(ch, "_DRIVER_RELEASE", ch._BFLOAT16_DRIVERS[0])
    ch._encode_bfloat16_with_numpy()
    ch._encode_bfloat16_with_numpy()
    writer = BFloat16._write_column_binary
    assert writer is not own
    assert writer.__wrapped__ is own  # type: ignore[attr-defined]


def test_importing_the_client_loads_no_numpy() -> None:
    check = "import sys, server.core.ch; print('numpy' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", check], cwd=_ROOT, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"
