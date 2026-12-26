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
    `audience`, the audience's principal string, '' when the answer reads as the asker."""

    home: str
    namespaces: tuple[str, ...]
    unread_count: int = 0
    audience: str = ""

    @classmethod
    def alone(cls, home: str) -> AnswerSet:
        """The set of an answer that reads its home namespace alone."""
        return cls(home, (home,))


class OverLimit(Exception):
    """The request names more namespaces, home included, than one answer reads."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"{count} > {limit}")
        self.count, self.limit = count, limit


class HomeLeftOut(Exception):
    """The delegation could not carry the home namespace into the answer token."""


def candidates(declared: Sequence[str] | None, *, home: str, limit: int) -> tuple[str, ...]:
    """Home first, then the declared names, stripped, without blanks and deduplicated in
    order; None declares none. More than `limit`, home included, raises OverLimit."""
    out = tuple(dict.fromkeys([home, *(n for n in (s.strip() for s in declared or ()) if n)]))
    if len(out) > limit:
        raise OverLimit(len(out), limit)
    return out


def assemble(candidates: Sequence[str], kept: Collection[str], *, audience: str) -> AnswerSet:
    """The `candidates` that are in `kept`, in candidate order; the rest are counted.
    Raises HomeLeftOut when the first candidate, the home namespace, is not kept."""
    home = candidates[0]
    members = tuple(n for n in candidates if n in kept)
    if not members or members[0] != home:
        raise HomeLeftOut(home)
    return AnswerSet(home, members, len(candidates) - len(members), audience)


__all__ = ["AnswerSet", "HomeLeftOut", "OverLimit", "assemble", "candidates"]
