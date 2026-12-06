"""The curator's prompts: what the model step of an `assist` pass asks, and the closed
sets its answer is read against.

The system text is a constant: no text of a namespace enters it. The namespace's guide
and the proposal enter the user message, each inside a fence (`prompt_fence.fence`), so
the model reads both as data. The answer is one JSON object of two codes. Anything else
is no opinion: no word the model wrote is stored or shown.
"""

from __future__ import annotations

import json

from server.memory.domain.prompt_fence import FENCE_NOTE, fence

# Stored with every opinion's pass. A change to the system text or to the codes takes
# the next number, so a reader can tell which prompt an opinion answers.
PROMPT_VERSION = 1

# Each verdict with the title every client shows for it.
VERDICT_TITLES: dict[str, str] = {
    "fits": "Fits the guide",
    "does_not_fit": "Does not fit the guide",
    "unclear": "Unclear",
}
# Each reason with the title every client shows for it.
REASON_TITLES: dict[str, str] = {
    "in_scope": "The guide covers it",
    "outside_scope": "The guide does not cover it",
    "not_durable": "True for a moment, a task or one person only",
    "sensitive": "A secret or personal data",
    "unclear": "The guide or the fact does not say enough",
}

_OPINION_TASK = (
    "You review one fact proposed for a team's shared memory. The team's guide says what "
    "that memory holds. Say whether the proposed fact belongs in it.\n"
    'Answer with one JSON object and nothing else: {"verdict": "...", "reason": "..."}.\n'
    '"verdict" is one of: "fits", "does_not_fit", "unclear".\n'
    '"reason" is one of: "in_scope" (the guide covers it), "outside_scope" (the guide '
    'does not cover it), "not_durable" (true for a moment, a task or one person only), '
    '"sensitive" (a secret or personal data), "unclear" (the guide or the fact does not '
    "say enough).\n"
    "Use no other key and no other value, and write no explanation."
)
OPINION_SYSTEM = f"{_OPINION_TASK}\n\n{FENCE_NOTE}"

# The labels of the two fences of the user message.
GUIDE_LABEL = "namespace_guide"
PROPOSAL_LABEL = "proposal"


def opinion_user(guide: str, proposal: str, nonce: str) -> str:
    """The user message for one proposal: the guide, then the proposed fact, each inside
    a fence closed by `nonce`. Nothing of either is outside its fence."""
    return (
        f"GUIDE:\n{fence(GUIDE_LABEL, guide, nonce)}\n\n"
        f"PROPOSED FACT:\n{fence(PROPOSAL_LABEL, proposal, nonce)}"
    )


def parse_opinion(text: str) -> tuple[str, str] | None:
    """The verdict and the reason of the model's answer `text`; None for an answer that
    is not exactly one JSON object holding the two keys, each with a code of its set."""
    try:
        answer = json.loads(text)
    except ValueError:
        return None
    if not isinstance(answer, dict) or set(answer) != {"verdict", "reason"}:
        return None
    verdict, reason = answer["verdict"], answer["reason"]
    if not isinstance(verdict, str) or not isinstance(reason, str):
        return None
    if verdict not in VERDICT_TITLES or reason not in REASON_TITLES:
        return None
    return verdict, reason
