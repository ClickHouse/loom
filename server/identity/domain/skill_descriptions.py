"""Close-description findings for a skill's session listing line.

A published skill reaches a session as one line in `context.pack`'s `skills` section:
`- <namespace>/<name>: <description>`, with the description collapsed onto one line and
cut to its first `LISTING_DESCRIPTION_CHARS` (96) characters. A session chooses which
skill to load from that line alone.

`description_findings` reports the finding `description_close` whenever a draft's
listing description matches that of another served skill in the namespace (or a
built-in skill), either in the same words after the instruction sync's normalization
(`instruction_lines.rule_tokens`), or at or above the calibration's close cut
(`instruction_close_threshold`) when cosine similarities are supplied. It refuses
nothing and quotes no text from any description: each message names only the other
skill, states when the two descriptions only differ after the 96-character listing cut,
and explains what to do.

Pure: no I/O. The caller supplies the peer skills the caller is allowed to list and any
precomputed cosine similarities.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from server.identity.domain.skill_format import (
    LISTING_DESCRIPTION_CHARS,
    SKILL_FILE,
    Note,
    _Notes,
    listing_description,
)
from server.memory.domain.instruction_lines import rule_tokens

CODE = "description_close"
# not a setting: a report's size, the same on every build that answers the finding
DESCRIPTION_FINDINGS_MAX = 20

_TEAM_REMEDY = (
    "Rewrite the opening so a session can tell them apart, merge the two, or archive one."
)
_BUILTIN_REMEDY = (
    "Rewrite the opening so a session can tell when to load this skill beside the built-in."
)


@dataclass(frozen=True)
class ListedSkill:
    """One published skill a session's listing carries: a built-in (`builtin=True`,
    empty `namespace`) or a team skill of a namespace the caller may list."""

    namespace: str
    name: str
    description: str
    builtin: bool = False

    @property
    def label(self) -> str:
        """How a finding names this skill: `<name>` for a built-in, `<namespace>/<name>`
        for a namespace's skill."""
        if self.builtin or not self.namespace:
            return self.name
        return f"{self.namespace}/{self.name}"


def same_listing_words(a: str, b: str) -> bool:
    """Whether `a` and `b` hold the same words after instruction-sync normalization
    (`instruction_lines.rule_tokens`). Punctuation-only strings fall back to
    case-folded equality so they still match themselves without matching empty text."""
    ta, tb = rule_tokens(a), rule_tokens(b)
    if ta or tb:
        return ta == tb
    return bool(a) and a.casefold() == b.casefold()


def only_differ_after_cut(draft_description: str, peer_description: str) -> bool:
    """True when two descriptions match within the first `LISTING_DESCRIPTION_CHARS`
    characters and differ in full normalized words past that cut."""
    draft_full = " ".join(draft_description.split())
    peer_full = " ".join(peer_description.split())
    if len(draft_full) <= LISTING_DESCRIPTION_CHARS and len(peer_full) <= LISTING_DESCRIPTION_CHARS:
        return False
    return not same_listing_words(draft_full, peer_full)


def peer_order(peers: Sequence[ListedSkill]) -> list[ListedSkill]:
    """Deterministic comparison order: team skills first by `(namespace, name)`, then
    built-ins by `name`."""
    return sorted(peers, key=lambda p: (p.builtin, p.namespace, p.name))


def _message(peer: ListedSkill, *, exact: bool, after_cut: bool) -> str:
    other = f"the built-in skill `{peer.name}`" if peer.builtin else f"skill `{peer.label}`"
    remedy = _BUILTIN_REMEDY if peer.builtin else _TEAM_REMEDY
    if exact and after_cut:
        return (
            f"The first {LISTING_DESCRIPTION_CHARS} characters of `description` match "
            f"{other}; the two only differ after the {LISTING_DESCRIPTION_CHARS}-character "
            f"listing cut, so a session sees the same listing line. {remedy}"
        )
    if exact:
        return (
            f"The listing description matches {other}, so a session cannot tell the two "
            f"apart from its listing. {remedy}"
        )
    return (
        f"The listing description is close in meaning to {other}, so a session may pick "
        f"either one from its listing. {remedy}"
    )


def description_findings(
    namespace: str,
    name: str,
    description: str,
    peers: Sequence[ListedSkill],
    *,
    listed: bool = True,
    close_scores: Mapping[ListedSkill, float] | None = None,
    threshold: float | None = None,
) -> list[Note]:
    """The `description_close` findings for a skill `(namespace, name)` with `description`
    compared against `peers`.

    Unlisted drafts (`disable-model-invocation: true`), drafts without a valid name or
    non-empty listing description, and the skill itself across revisions (`not peer.builtin`
    with matching `namespace` and `name`) produce nothing. At most
    `DESCRIPTION_FINDINGS_MAX` findings are returned, in `peer_order`.
    """
    draft_shown = listing_description(description)
    if not (listed and name and draft_shown):
        return []
    notes = _Notes()
    for peer in peer_order(peers):
        if not peer.builtin and peer.namespace == namespace and peer.name == name:
            continue
        peer_shown = listing_description(peer.description)
        if not peer_shown:
            continue
        exact = same_listing_words(draft_shown, peer_shown)
        semantic = (
            not exact
            and threshold is not None
            and threshold > 0
            and close_scores is not None
            and close_scores.get(peer, 0.0) >= threshold
        )
        if not (exact or semantic):
            continue
        after_cut = exact and only_differ_after_cut(description, peer.description)
        subject = f"builtin:{peer.name}" if peer.builtin else f"team:{peer.namespace}/{peer.name}"
        notes.find(
            CODE,
            SKILL_FILE,
            0,
            _message(peer, exact=exact, after_cut=after_cut),
            subject=subject,
        )
        if len(notes.findings) == DESCRIPTION_FINDINGS_MAX:
            break
    return notes.findings
