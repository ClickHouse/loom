"""The spellings of a secret a repository job could print, and their masking.

A job that holds a secret in its environment can print it as it is, URL- or
form-encoded, or base64-encoded: alone, or inside a Basic pair whose user is not
known. `spellings` covers those forms; `sandbox.run_job` replaces each with a mask
before a caller logs or records the output.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Sequence
from urllib.parse import quote, quote_plus

# The shortest base64 run `spellings` gives. Inside longer base64 text a secret of one
# or two bytes decides at most two characters, which any base64 text holds; from
# three bytes on, every offset gives a run of three or more.
_MIN_BASE64_CHARS = 3


def spellings(secret: str, *, user: str = "") -> tuple[bytes, ...]:
    """The spellings of `secret` a child could print: as the environment holds it
    (`os.fsencode`, so a value that is not UTF-8 is its own bytes), percent-encoded
    whole, form-encoded, and base64 in the standard and URL-safe alphabets. A base64
    copy inside longer encoded text, such as a Basic pair, shares its first and last
    characters with the bytes around it, so for each of the three offsets a byte can
    have in a base64 group the spelling is the run of characters that only the secret
    determines; a secret of one or two bytes has no such run, so in longer base64
    text it is masked only as its own whole encoding. With `user`, also the whole
    Basic pair `user:secret`. Longest first."""
    raw = os.fsencode(secret)
    if not raw:
        return ()
    forms = {raw, quote(raw, safe="").encode(), quote_plus(raw).encode()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        forms.add(encode(raw))
        if user:
            forms.add(encode(os.fsencode(user) + b":" + raw))
        for offset in range(3):
            run = encode(bytes(offset) + raw)[(offset * 8 + 5) // 6 : (offset + len(raw)) * 8 // 6]
            if len(run) >= _MIN_BASE64_CHARS:
                forms.add(run)
    return tuple(sorted(forms, key=len, reverse=True))


def redact(output: bytes, secrets: Sequence[bytes], mask: bytes) -> bytes:
    """`output` with every spelling in `secrets` replaced by `mask`. Every copy is
    found in `output` as printed, overlapping ones included, and copies that overlap
    or touch become one mask: a short secret never matches inside a mask or breaks
    the match of a longer one, and two overlapping copies leave no part of either."""
    spans: list[tuple[int, int]] = []
    for secret in {s for s in secrets if s}:
        at = output.find(secret)
        while at >= 0:
            spans.append((at, at + len(secret)))
            at = output.find(secret, at + 1)
    if not spans:
        return output
    spans.sort()
    pieces: list[bytes] = []
    kept = 0
    begin, end = spans[0]
    for at, stop in spans[1:]:
        if at > end:
            pieces += (output[kept:begin], mask)
            kept, begin, end = end, at, stop
        else:
            end = max(end, stop)
    pieces += (output[kept:begin], mask, output[end:])
    return b"".join(pieces)


__all__ = ["redact", "spellings"]
