"""Choose turns from a chronological page or window without a model call."""

from collections.abc import Sequence

from server.memory.domain.passage_trim import _content_token_set, token_set_is_near_duplicate

# Leave room for a sentence per sample, even when most turns are long.
_CHARS_PER_TURN = 120  # not a setting: the caller sets the total character budget


def _distinct(turns: Sequence[tuple[str, str]]) -> list[int]:
    """Reserve both ends before deduplication so a retry cannot displace the conclusion."""
    first = next((i for i, (role, _) in enumerate(turns) if role == "user"), 0)
    last = len(turns) - 1
    if first == last:
        return [last]
    seen = {turns[first][1], turns[last][1]}
    tokens = [_content_token_set(text) for text in seen]
    indices = [first]
    for i in range(first + 1, last):
        text = turns[i][1]
        if text in seen:
            continue
        seen.add(text)
        candidate = _content_token_set(text)
        if any(token_set_is_near_duplicate(candidate, prior) for prior in tokens):
            continue
        tokens.append(candidate)
        indices.append(i)
    return [*indices, last]


def sketch(turns: Sequence[tuple[str, str]], max_chars: int) -> list[tuple[int, int]]:
    """Return (index, characters) pairs for the selected (speaker, text) turns."""
    if not turns:
        return []
    indices = _distinct(turns)
    count = max(2, max_chars // _CHARS_PER_TURN)
    if len(indices) > count:
        # The first and last sample land exactly on the two anchors.
        indices = [indices[round(i * (len(indices) - 1) / (count - 1))] for i in range(count)]

    # Give unused space from short turns to the longer ones.
    cuts: dict[int, int] = {}
    for i in sorted(indices, key=lambda i: len(turns[i][1])):
        share = max_chars // (len(indices) - len(cuts))
        cuts[i] = min(len(turns[i][1]), share)
        max_chars -= cuts[i]
    return [(i, cuts[i]) for i in indices]
