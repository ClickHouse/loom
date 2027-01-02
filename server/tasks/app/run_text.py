"""A run's free text as it is stored: without what it repeats of the caller's private notes,
cleaned (`run_text.clean`), then emptied when a blacklist pattern of the run's namespace
matches it, the hit counted, as `observe.record` keeps a step but not its content."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from server.memory.app import blacklist_guard, private_echo
from server.tasks.domain.run_text import clean


async def masked(
    org: str, namespace: str, values: Mapping[str, tuple[str, int]]
) -> tuple[dict[str, str], list[str]]:
    """Each named text (`field: (text, limit)`) as it is stored, cleaned to its limit; and
    each field a blacklist pattern of `namespace` emptied, as `"<field>: blacklisted"`."""
    texts = await unechoed(org, namespace, [text for text, _ in values.values()])
    limits = [limit for _, limit in values.values()]
    cleaned = {f: clean(t, limit) for f, t, limit in zip(values, texts, limits, strict=True)}
    blocked = await _blacklisted(org, namespace, cleaned.values())
    skipped = [f"{f}: blacklisted" for f, text in cleaned.items() if text in blocked]
    return {f: "" if text in blocked else text for f, text in cleaned.items()}, skipped


async def masked_texts(org: str, namespace: str, texts: Sequence[tuple[str, int]]) -> list[str]:
    """Each `(text, limit)` in order, stored as `masked` stores a named one."""
    stored, _ = await masked(org, namespace, {str(i): text for i, text in enumerate(texts)})
    return list(stored.values())


async def unechoed(org: str, namespace: str, texts: Sequence[str]) -> Sequence[str]:
    """`texts` without what they repeat of the caller's private notes. Each is '' while those
    cannot be read: a run is worth its row without them. A close has read them before it
    writes, and is refused instead."""
    if not any(texts):
        return texts
    try:
        return await private_echo.unechoed(org, namespace, tuple(texts))
    except private_echo.PrivateNotesUnread:
        return [""] * len(texts)


async def _blacklisted(org: str, namespace: str, texts: Iterable[str]) -> set[str]:
    """The cleaned `texts` a blacklist pattern of `namespace` matches, each hit counted:
    one check per distinct non-empty text."""
    blocked: set[str] = set()
    for text in dict.fromkeys(t for t in texts if t):
        hit = await blacklist_guard.find_match(org=org, namespace=namespace, value=text)
        if hit is not None:
            await blacklist_guard.note_hit(hit.pattern_id, org=org, namespace=namespace)
            blocked.add(text)
    return blocked
