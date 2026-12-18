"""How many tokens an embedder counts in a text, and the one explicit cut of a text to
its limit. Pure: the embedders and the code that sizes their inputs share it."""

from __future__ import annotations

from typing import Final, Protocol

# Appended to a text cut short for embedding; the stored text keeps its whole content.
TRUNCATION_MARK: Final = "\n…[truncated for embedding]"

_PROBES: Final = 24  # not a setting: bounds the counts one cut makes


class TokenCounter(Protocol):
    """An embedder's own token count and the most tokens one input may hold."""

    model_name: str

    @property
    def max_input_tokens(self) -> int | None:
        """None only for an endpoint whose limit the deployment does not state."""
        ...

    def count_tokens(self, text: str) -> int: ...


def fit_text(text: str, counter: TokenCounter, limit: int | None) -> tuple[str, bool]:
    """`text`, or its longest head that holds TRUNCATION_MARK within `limit` tokens by
    `counter`, and whether it was cut. No limit: unchanged.

    The head is searched with at most `_PROBES` counts in all: a first guess in
    proportion to the whole text's count, a gallop toward the side not yet known, then a
    bisection. Counts are not monotone under subword merges, so the answer is the
    longest head a count proved to fit, never one inferred from its neighbours."""
    if limit is None:
        return text, False
    n = counter.count_tokens(text)
    if n <= limit:
        return text, False
    probes = _PROBES - 1

    def fits(k: int) -> bool:
        nonlocal probes
        probes -= 1
        return counter.count_tokens(text[:k] + TRUNCATION_MARK) <= limit

    best: int | None = None
    lo, hi = 0, len(text)  # a head of `hi` code points is known not to fit
    k = len(text) * limit // n
    step = max(1, k // 16)
    if fits(k):
        best = lo = k
        while probes and (k := k + step) < hi:  # gallop up to the first head too long
            if not fits(k):
                hi = k
                break
            best = lo = k
            step *= 2
    else:
        hi = k
        while probes and hi > 0:  # gallop down to the first head that fits
            k = max(0, hi - step)
            if fits(k):
                best = lo = k
                break
            hi = k
            step *= 2
    while probes and best is not None and hi - lo > 1:
        mid = (lo + hi) // 2
        if fits(mid):
            best = lo = mid
        else:
            hi = mid
    if best is None:  # not even the mark fits: no setting allows a limit this small
        return "", True
    return text[:best] + TRUNCATION_MARK, True
