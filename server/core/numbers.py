"""Checks for the numbers a client or a shared document hands the server, and the forms
a reader is shown them in."""

from __future__ import annotations

import math
import struct
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, Final

from pydantic import AfterValidator, ValidationInfo
from pydantic_core import PydanticCustomError

# The validation context of a call's body: each transport validates the body against its
# op's input model in it, and nothing else validates in it.
FROM_THE_WIRE: Final[Mapping[str, bool]] = MappingProxyType({"from_the_wire": True})


def _finite_from_the_wire(value: float, info: ValidationInfo) -> float:
    """`value`, refused when a transport validates it in a call's body (`FROM_THE_WIRE`)
    and it is no finite Float32 value: an infinity or a NaN, with the error pydantic gives
    a float that `allow_inf_nan=False` refuses, or a finite number past a Float32's range
    (`FLOAT32_MAX`). Any other validation takes it."""
    if info.context is not FROM_THE_WIRE:
        return value
    if not math.isfinite(value):
        raise PydanticCustomError("finite_number", "Input should be a finite number")
    if abs(value) > FLOAT32_MAX:
        raise PydanticCustomError("float32_number", "Input should be a number a Float32 holds")
    return value


# A number of an op's input that a handler stores as sent in a Float32 column. A call sends
# a finite Float32 value: JSON has no token for an infinity or a NaN, and Python's parser
# reads `NaN`, `Infinity` and a literal past a float's range (`1e999`) as one all the same;
# a finite number past a Float32's range is one the column's insert does not take. The
# Postgres memory authority refuses the same numbers in a memory row at its commit
# (`pg_memory.encode_row`). The refusal is the transport's alone, not a field constraint:
# the server builds the same input models from stored rows (a move, a revision, a
# snapshot), and carries a row's number as the row holds it.
WireFloat = Annotated[float, AfterValidator(_finite_from_the_wire)]


def finite_non_negative(value: Any) -> bool:
    """An int or float (not a bool) that is finite and >= 0; an int too large for
    a float is not finite."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def parse_budget_value(raw: Any) -> int | float | None:
    """A latency budget override entry: int/float milliseconds, or "<n>x" multiplier
    returned as a float factor. None when unusable (negative, not finite)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return int(raw) if finite_non_negative(raw) else None
    if isinstance(raw, str):
        text = raw.strip().lower()
        try:
            number = float(text.removesuffix("x"))
        except ValueError:
            return None
        if not finite_non_negative(number):
            return None
        return number if text.endswith("x") else int(number)
    return None


FLOAT32_MAX = 3.4028234663852886e38  # not a setting: the largest finite Float32


def float32(value: float) -> float:
    """`value` rounded as a Float32 column stores it, for a comparison that must agree
    with ClickHouse's."""
    return float(struct.unpack("f", struct.pack("f", float(value)))[0])


def float32_shown(value: Any) -> float | None:
    """A Float32 column's value as it was set, for a reader: rounded to six places, past
    which a Float32 read back holds digits nobody set (0.1 reads 0.10000000149011612);
    None for NULL."""
    return None if value is None else round(float(value), 6)


def percent(share: float) -> int:
    """A share as a whole percent, halves rounded up as the dashboard rounds them."""
    return math.floor(share * 100 + 0.5)
