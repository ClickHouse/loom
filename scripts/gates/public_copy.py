"""The names and citations repository text carries none of.

Adjacent products, people, contributor handles, internal hosts, repositories, projects
and namespaces of one deployment, and the tracker source's product name, kept as salted
digests so this module names none of them; and the patterns of a paper or
design-decision citation, an internal host and a personal address.
`tests/unit/test_public_copy.py` holds the tree to them, and `bench/redteam_rounds.py`
drops an attacker's passage that carries one, since the release pull request commits
its archive.
"""

from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Iterator

# A name's digest (`digest`) is of its lowercase form, separators as written:
#   python -c 'from scripts.gates.public_copy import digest; print(digest("<name>"))'
BANNED_DIGESTS = frozenset(
    {
        "019223553f0b5e07",
        "01f3a416c45e252a",
        "0c52ce0ffa591ba8",
        "1321e95ab8255216",
        "17e257a2797cd452",
        "1c350715de618495",
        "283989ba567ec51a",
        "2ec40d25094e9c00",
        "3320129ca98837c9",
        "38957521bc93f876",
        "395d4bcaf29ed263",
        "425e9c6d24d1cfc0",
        "444b8c3e0920d233",
        "467874561477f904",
        "47f364d8b603dcf8",
        "4a767e4fea639659",
        "4aa3248d2b761fe2",
        "5191061343599a0e",
        "541993920ecc1db5",
        "559fc465edeee205",
        "5865a4b052a5fc95",
        "5a80da1f842bb160",
        "5acdd40876802776",
        "5c5d5912049c463b",
        "5dd01599340bdf08",
        "5e83c7a75d7380f4",
        "621f3b25c4fdc3b2",
        "62698bd32fbc0530",
        "678022bdfa02332a",
        "6ca571903658b54a",
        "711988538eb118ed",
        "72cfcb785d9cfe9f",
        "73bb0f92f91f1902",
        "741ea518ee031a43",
        "75633bf4de788dea",
        "7a90b18924dc90e4",
        "7e94ed7913da6bb3",
        "89c5fe8ade9d289b",
        "89de11ac38c5805b",
        "8e546cf9c96c49fa",
        "92acaee9c4397a15",
        "9348e28964bfc5d4",
        "96bf17001b2589f1",
        "98711209ae005677",
        "a4e9fea03670fe7c",
        "a9103d27ec81eb6c",
        "aafb017cd8bc8fde",
        "aeb831d00afaf3c4",
        "af96b890924d1287",
        "b32db929ca6849ed",
        "b7025b291e831af2",
        "bc25c8cf48ee0eed",
        "c6314bdacc696a4a",
        "d0d3283b834e228d",
        "d24f515a1740d751",
        "d4742e066957f8d2",
        "d5f83d20dcfb2736",
        "e0b34c970e71df8c",
        "e80f51916307a1ed",
        "e8cdb5c54d2d5256",
        "ea202b8d8b85457e",
        "eca3f6d456c7109a",
        "f19bdeaa038c8e67",
        "f31b2a7473c2d401",
        "f9c0b22693a6fa06",
        "fa7030c98add4cfa",
        "fa7f0e6f380cf621",
    }
)
SALT = b"loom-public-copy:"
# A run of words joined by "-", "_", "." or one space; its windows of up to three words
# are checked with the separators the line has, so `name_name` (an identifier),
# `name-name` (a name) and `name name` (prose) are told apart.
_RUN = re.compile(r"[a-z0-9]+(?:[-_. ][a-z0-9]+)*")
_WINDOW = 3

PATTERNS = {
    "paper citation": re.compile(r"arxiv|\bet al\.", re.IGNORECASE),
    "decision-record citation": re.compile(r"\b[Dd]ecisions? \d{3,5}\b|docs/decisions/\d"),
    "internal host": re.compile(r"\bubuntu-[0-9a-z]{2}(?![\w.])|\.ts\.net\b"),
    # Public security, conduct and feedback inboxes identify organizational roles,
    # not individuals; personal addresses at the project's domain stay private.
    "personal address": re.compile(
        r"\b(?!(?:security|conduct|feedback)@)[A-Za-z0-9._%+-]+@clickhouse\.com\b",
        re.IGNORECASE,
    ),
}


def digest(name: str) -> str:
    return hashlib.sha256(SALT + name.encode()).hexdigest()[:16]


@functools.cache
def is_banned(window: str) -> bool:
    return digest(window) in BANNED_DIGESTS


def _banned(line: str) -> Iterator[str]:
    for run in _RUN.findall(line.lower()):
        parts = re.split(r"([-_. ])", run)
        words, seps = parts[0::2], parts[1::2]
        for i in range(len(words)):
            window = words[i]
            for j in range(i, min(i + _WINDOW, len(words))):
                if j > i:
                    window += seps[j - 1] + words[j]
                if is_banned(window):
                    yield window


def banned_windows(line: str) -> list[str]:
    """Every banned name in `line`, as the words it was found as."""
    return list(_banned(line))


def banned_in(line: str) -> str:
    """The first banned name in `line`, as the words it was found as, or ""."""
    return next(_banned(line), "")


def public(text: str) -> bool:
    """Whether `text` names nothing banned and matches no pattern."""
    return not banned_in(text) and not any(p.search(text) for p in PATTERNS.values())
