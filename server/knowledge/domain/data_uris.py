"""Inline media in conversation turns. The recording hook uses the same grammar."""

from __future__ import annotations

import re

from server.memory.domain.sensitivity import reads_high

# Each field stops before its separator. In particular no field consumes a colon,
# so even a run of incomplete data: headers is scanned in linear time.
_TOKEN = r"[a-z0-9!$&^_.+%~-]+"
_INLINE = re.compile(
    rf"(?<![a-z0-9+.-])(data:(?:{_TOKEN}/{_TOKEN})?(?:;{_TOKEN}={_TOKEN})*;base64,)"
    r"[a-z0-9+/]+={0,2}",
    re.ASCII | re.IGNORECASE,
)


SENSITIVITY_CHANGE = "Removing inline data would change the turn's sensitivity."


class SensitivityChange(ValueError):
    """A turn would cross the high-sensitivity boundary if its payload were removed."""


def elide_data_uris(text: str) -> str:
    """Keep the original headers and all text outside inline base64 payloads."""
    if ":" not in text:
        return text
    result = _INLINE.sub(r"\g<1>[elided]", text)
    # Later reads and embedding repairs classify the stored text again.
    if result != text and reads_high(text) != reads_high(result):
        raise SensitivityChange(SENSITIVITY_CHANGE)
    return result
