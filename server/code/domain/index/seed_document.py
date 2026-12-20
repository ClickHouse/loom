"""The control-state keys of code seed documents (`server/code/app/index/seed_state.py`).

A namespace's build from a base keeps its state in one document of the control-state store,
keyed `seed/<org>:<namespace>`, each component percent-encoded so that a `:` inside a name
cannot move the separator. The key format is shared with the erasure census, which counts
those documents without importing the code domain's app layer.
"""

from __future__ import annotations

from urllib.parse import quote, unquote

PREFIX = "seed/"


def _part(text: str) -> str:
    return quote(text, safe="")


def org_prefix(org: str) -> str:
    """Every key of `org` starts with it and no key of another org does: the separator cannot
    occur inside an encoded component."""
    return f"{PREFIX}{_part(org)}:"


def key_for(org: str, namespace: str) -> str:
    return f"{org_prefix(org)}{_part(namespace)}"


def split_key(key: str) -> tuple[str, str]:
    org, _, namespace = key[len(PREFIX) :].partition(":")
    return unquote(org), unquote(namespace)
