"""The audience label of each conversation, profile and tracker hit of a `search.query`
answer (`server.auth.audience_label`). A memory hit is labelled by the memory leg
(`hit_labels`), a document hit by its search and a catalogue hit by its section, and a
live hit is the asker's own (`LiveSearchHit.audience_label`), so those sections are not
read here. A conversation hit only its writers may read and a profile section kept for
one user come labelled `personal` from their legs. A tracker issue is labelled where it
is read (`label_issues`), in the org that read it: under a code scope the scope's, not
the search's, whose labels `audience_labels` reads as another org's.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any, Final

from server.auth import audience_label
from server.core.ifc import UNKNOWN

# The sections `label_sections` labels, each of whose hits is listed under `results`.
_SECTIONS: Final = ("conversations", "profile")


def _unlabelled(payload: dict[str, Any], namespace: str) -> Iterator[tuple[dict[str, Any], str]]:
    """Each hit of the sections that carries no label, with the namespace it is stored in:
    its own, else `namespace`, the addressed one."""
    for name in _SECTIONS:
        section = payload.get(name)
        hits = section.get("results") if isinstance(section, dict) else None
        for h in hits if isinstance(hits, list) else ():
            if isinstance(h, dict) and "audience_label" not in h:
                yield h, str(h.get("namespace") or "") or namespace


async def label_sections(org: str, payload: dict[str, Any], *, namespace: str) -> None:
    """Set `audience_label` on each conversation and profile hit of `payload` that has
    none, from one `audience_labels` call over the namespaces they are stored in
    (`namespace` for a hit that names none). A section that failed or was not searched
    holds no hit, and the verdict and every other field are left as they are."""
    hits = list(_unlabelled(payload, namespace))
    labels = await audience_label.audience_labels(org, {home for _, home in hits}) if hits else {}
    for h, home in hits:
        h["audience_label"] = labels[home]


async def label_issues(org: str, issues: Iterable[dict[str, Any]]) -> None:
    """Set `audience_label` on each of `issues`, tracker records read in `org`, from one
    `audience_labels` call over the namespaces they name; one that names none reads
    `unknown`."""
    held = [(issue, str(issue.get("namespace") or "")) for issue in issues]
    homes = {home for _, home in held} - {""}
    labels = await audience_label.audience_labels(org, homes) if homes else {}
    for issue, home in held:
        issue["audience_label"] = labels.get(home, UNKNOWN)


__all__ = ["label_issues", "label_sections"]
