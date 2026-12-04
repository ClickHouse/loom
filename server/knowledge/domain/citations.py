"""The matcher of `knowledge.citations.check`: whether a quote stands in a text, exactly.

Both sides are `canonical_document_text` output (NFKC, stripped, whitespace collapsed),
so a quote matches across line breaks and compatibility forms and across nothing else:
no letter case, punctuation or markup is ignored. A match is named by a token,
`start:length:sha256`, counted in code points of the canonical text. The token is a
value to send back, not a position in any text an op serves.
"""

from __future__ import annotations

from server.core.hashing import sha256_text


def text_sha256(canonical: str) -> str:
    """The hash that names a text; '' for text that does not encode as UTF-8."""
    try:
        return sha256_text(canonical)
    except UnicodeEncodeError:
        return ""


def locate(canonical: str, needle: str) -> str:
    """The token of the first place `needle` stands in `canonical`; '' when it does not."""
    start = canonical.find(needle)
    return "" if start < 0 else f"{start}:{len(needle)}:{sha256_text(needle)}"


def holds(canonical: str, token: str) -> bool:
    """Whether `canonical` holds, at the token's place, text of its length and hash."""
    start, length, sha = token.split(":")
    held = canonical[int(start) : int(start) + int(length)]
    return len(held) == int(length) and text_sha256(held) == sha


def token_length(token: str) -> int:
    """How many characters of canonical text the token names."""
    return int(token.split(":")[1])
