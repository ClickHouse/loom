"""The control-state keys of code seed documents (`server/code/app/index/seed_state.py`).

A namespace's build from a base keeps its state in one document of the control-state store,
keyed `seed/<org>:<namespace>`. The key format is shared with the erasure census, which counts
those documents without importing the code domain's app layer.
"""

from __future__ import annotations

PREFIX = "seed/"


def key_for(org: str, namespace: str) -> str:
    return f"{PREFIX}{org}:{namespace}"


def org_prefix(org: str) -> str:
    return f"{PREFIX}{org}:"


def split_key(key: str) -> tuple[str, str]:
    org, _, namespace = key[len(PREFIX) :].partition(":")
    return org, namespace
