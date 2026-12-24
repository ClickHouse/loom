"""Test-time learning is retrieval of labelled examples.

In "test-time learning", thousands of labelled examples arrive as context,
then a new input must be classified. Plain retrieval does poorly on it,
because it returns passages that *mention* the input, not examples that
*demonstrate* the label. Loom stores examples as memories with a `label:<value>` tag; this
module turns the nearest labelled memories into a vote and a few-shot
block. Pure; the handler owns the search and the tag read.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from server.memory.domain.prompt_fence import UNTRUSTED_NOTE, fence_data, new_nonce


@dataclass(frozen=True)
class Demonstration:
    memory_key: str
    text: str
    label: str
    similarity: float
    # `imported` or `external` when the example's memory was copied from outside Loom;
    # '' for any other.
    source_class: str = ""


@dataclass
class Vote:
    votes: dict[str, float] = field(default_factory=dict)
    predicted: str = ""
    margin: float = 0.0  # top vote minus runner-up, both normalised to sum 1


def label_of(tags: Iterable[str], prefix: str) -> str:
    """The first tag carrying the prefix, minus the prefix; '' when none."""
    for t in tags:
        t = str(t or "")
        if t.startswith(prefix) and len(t) > len(prefix):
            return t[len(prefix) :].strip()
    return ""


def vote(demos: Sequence[Demonstration]) -> Vote:
    """Similarity-weighted vote over labels, normalised to sum 1 (kNN with
    cosine weights)."""
    raw: dict[str, float] = {}
    for d in demos:
        if not d.label:
            continue
        raw[d.label] = raw.get(d.label, 0.0) + max(0.0, float(d.similarity))
    total = sum(raw.values())
    if total <= 0:
        return Vote()
    norm = {k: round(v / total, 6) for k, v in sorted(raw.items(), key=lambda kv: (-kv[1], kv[0]))}
    ordered = list(norm.values())
    margin = ordered[0] - (ordered[1] if len(ordered) > 1 else 0.0)
    return Vote(votes=norm, predicted=next(iter(norm)), margin=round(margin, 6))


def few_shot_block(demos: Sequence[Demonstration], *, max_chars: int = 6000) -> str:
    """Demonstrations rendered for a prompt, nearest first, trimmed to a
    budget so a long example set cannot flood the caller's context. A copied example's
    pair is fenced whole as data (`fence_data`), under a nonce drawn from the pair under
    the fence secret, so the same example renders the same bytes and its writer cannot
    know the closing marker; a block that fences one opens with the sentence that says
    what the markers mean (`UNTRUSTED_NOTE`), counted in the budget."""
    lines: list[str] = []
    used = 0
    noted = False
    for d in demos:
        if not d.label:
            continue
        entry = f"Input: {d.text.strip()}\nLabel: {d.label}"
        lead = 0
        if d.source_class:
            entry = fence_data("example", entry, new_nonce(entry))
            lead = 0 if noted else len(UNTRUSTED_NOTE) + 2
        if used + lead + len(entry) > max_chars and lines:
            break
        lines.append(entry)
        used += lead + len(entry) + 2
        noted = noted or bool(lead)
    return "\n\n".join([UNTRUSTED_NOTE, *lines] if noted else lines)
