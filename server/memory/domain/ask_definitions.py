"""The definitions of one name in a memory.ask window.

A definition a search served carries the other live definitions of its names
(`use_guidance.definition_dispute`). The answering model reads every one of them, is told
to prefer none, and is told that a later date replaces nothing: a second definition of a
name is another team's or an open disagreement, never a correction of the first. The
policy is fixed. Pure; no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from server.memory.domain.definition_disputes import ALLOWED, ALTERNATIVES, SCOPE_KEYS
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.prompt_fence import fence, fence_label
from server.memory.domain.use_guidance import DefinitionDisputeDetail, OtherClaim

# What stands for the text of a claim whose body the response does not carry.
_NO_TEXT = "(text not shown)"


def is_definition(m: Any) -> bool:
    """Whether a window row is a definition under a `definition/` key."""
    return str(getattr(m, "memory_type", "") or "") == DEFINITION and str(
        getattr(m, "memory_key", "") or ""
    ).startswith(DEFINITION_KEY_PREFIX)


def _detail(m: Any) -> DefinitionDisputeDetail | None:
    guidance = getattr(m, "use_guidance", None)
    detail = getattr(guidance, "definition_dispute", None)
    return detail if isinstance(detail, DefinitionDisputeDetail) else None


def other_claims(m: Any) -> list[OtherClaim]:
    """The other definitions of its names a definition row carries; none for any other
    row."""
    detail = _detail(m) if is_definition(m) else None
    return list(detail.others) if detail is not None else []


def holds_definitions_of_one_name(window: list[Any]) -> bool:
    """Whether a window may hold more than one definition of a name: one of its
    definitions lists other claims, or was not compared (its dispute reads `unknown`, or
    it has no guidance). A definition proven alone in its names is not one."""
    for m in window:
        if not is_definition(m):
            continue
        guidance = getattr(m, "use_guidance", None)
        if guidance is None or getattr(guidance, "dispute", "unknown") == "unknown":
            return True
        if other_claims(m):
            return True
    return False


def _scope(applies_to: dict[str, str]) -> str:
    declared = [f"{k}={fence_label(applies_to[k])}" for k in SCOPE_KEYS if k in applies_to]
    return ", ".join(declared) or "no declared scope"


def _mark(detail: DefinitionDisputeDetail, key: str, other: OtherClaim) -> str:
    """How `other` stands to the definition `key` whose dispute object lists it."""
    key = fence_label(key)
    if detail.state == ALTERNATIVES:
        return (
            f"ALTERNATIVE to {key}, applies to {_scope(other.applies_to)}; "
            f"{key} applies to {_scope(detail.applies_to)}"
        )
    if detail.state == ALLOWED:
        return f"BOTH APPLY with {key}"
    return f"DISPUTED with {key}"


@dataclass(frozen=True)
class WindowClaims:
    """How a window prints the other claims of its definitions."""

    # By a row's position: the mark its type parenthesis carries. Set on a row that is
    # another claim of a definition of the window, which is printed once, as that row.
    row_marks: dict[int, str] = field(default_factory=dict)
    # By a definition's position: the claims printed under it, each with its mark.
    printed: dict[int, list[tuple[OtherClaim, str]]] = field(default_factory=dict)

    def bodies(self) -> list[str]:
        """Each printed claim's key and text: parts of the request's fence nonce."""
        return [
            f"{other.memory_key}\x00{other.body or ''}"
            for claims in self.printed.values()
            for other, _ in claims
        ]

    def lines(self, at: int, nonce: str) -> list[str]:
        """The lines printed under the definition at `at`, each claim's text fenced
        under its own key."""
        return [
            f"[undated] [{other.memory_key}] (definition; {mark}) "
            f"{_NO_TEXT if other.body is None else fence(other.memory_key, other.body, nonce)}"
            for other, mark in self.printed.get(at, ())
        ]


def window_claims(window: list[Any]) -> WindowClaims:
    """The other claims of the window's definitions: a claim that is a row of the
    window marks that row, and every other one is printed under its definition."""
    rows: dict[str, int] = {}
    for i, m in enumerate(window):
        if is_definition(m):
            rows.setdefault(str(m.memory_key), i)
    claims = WindowClaims()
    for i in rows.values():
        detail = _detail(window[i])
        if detail is None:
            continue
        for other in detail.others:
            mark = _mark(detail, str(window[i].memory_key), other)
            if other.memory_key in rows:
                claims.row_marks.setdefault(rows[other.memory_key], mark)
            else:
                claims.printed.setdefault(i, []).append((other, mark))
    return claims


def claim_chars(m: Any) -> list[int]:
    """The characters of each claim a window may print under row `m`: its key and text."""
    return [len(o.memory_key) + len(o.body or _NO_TEXT) for o in other_claims(m)]


def evidence_rows(window: list[Any], cited: list[str]) -> list[Any]:
    """The rows an answer's citations rest on: the window rows it cites, in window
    order, and with each cited definition the other claims of its names, each as a row
    of its key and text. A claim cited by its own key is one too."""
    want = set(cited)
    shown = {str(getattr(m, "memory_key", "") or "") for m in window}
    out: list[Any] = []
    for m in window:
        key = str(getattr(m, "memory_key", "") or "")
        if key in want:
            out.append(m)
        for other in other_claims(m):
            if other.memory_key in shown or other.body is None:
                continue
            if key in want or other.memory_key in want:
                shown.add(other.memory_key)
                out.append(SimpleNamespace(memory_key=other.memory_key, content_excerpt=other.body))
    return out
