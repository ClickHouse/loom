"""The namespaces one assistant answer reads: its home namespace first, then the names the
request declared, in order, each kept only where the asker's gate and the delegation
admit it. A name left out is counted, never named. Pure: the gate's reads and the token
belong to the app layer (`server.assistant.app.answer_set`, `runtime.answer_token`)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class AnswerSet:
    """What an answer reads: `namespaces`, home first then request order, exactly the
    answer token's claims; `unread_count`, the candidates left out, each counted once;
    `audience`, the audience's principal string, '' when the answer reads as the asker;
    `cut`, those left out that the asker reads and the audience does not, in candidate
    order, which the answer's reads count apart and never read for it or name
    (`coverage_tally.AnswerCut`)."""

    home: str
    namespaces: tuple[str, ...]
    unread_count: int = 0
    audience: str = ""
    cut: tuple[str, ...] = ()


class OverLimit(Exception):
    """The request names more namespaces, home included, than one answer reads."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"{count} > {limit}")
        self.count, self.limit = count, limit


class HomeLeftOut(Exception):
    """The delegation could not carry the home namespace into the answer token."""


def candidates(declared: Sequence[str], *, home: str, limit: int) -> tuple[str, ...]:
    """Home first, then the declared names, which the caller stripped, without blanks and
    deduplicated in order. More than `limit`, home included, raises OverLimit."""
    out = tuple(dict.fromkeys([home, *filter(None, declared)]))
    if len(out) > limit:
        raise OverLimit(len(out), limit)
    return out


def names_to_check(candidates: Sequence[str]) -> list[str]:
    """The declared names the asker's gate checks: every candidate but the home namespace
    (`candidates[0]`), which is authorized as an ask is, and `*`, a token's claim on every
    namespace, which names no one namespace of a set and is left out and counted."""
    return [n for n in candidates[1:] if n != "*"]


def assemble(
    candidates: Sequence[str],
    kept: Collection[str],
    *,
    audience: str,
    cut: Collection[str] = (),
) -> AnswerSet:
    """The `candidates` that are in `kept`, in candidate order; the rest are counted, and
    those of them in `cut`, the names the audience cut from what the asker reads, kept
    apart in candidate order. Raises HomeLeftOut when the first candidate, the home
    namespace, is not kept."""
    home = candidates[0]
    members = tuple(n for n in candidates if n in kept)
    if not members or members[0] != home:
        raise HomeLeftOut(home)
    left_out = tuple(n for n in candidates[1:] if n in cut and n not in kept)
    return AnswerSet(home, members, len(candidates) - len(members), audience, left_out)


__all__ = ["AnswerSet", "HomeLeftOut", "OverLimit", "assemble", "candidates", "names_to_check"]
