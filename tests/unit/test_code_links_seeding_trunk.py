"""The code link pass of a repository whose trunk entry is being built from a base.

`branch_base.seed_bases` offers any entry of the same repository as the base of a new
one, so a `main` entry added after a release branch is the repository's trunk
(`repo_members`) while it holds rows copied from that branch. Those rows are not
readable until it publishes; the link pass reads none of them, because a seeding entry
has no `git_head` and `_link` waits behind its `*` marker before any candidate read."""

from __future__ import annotations

import pytest

from server.memory.app import code_links


@pytest.mark.asyncio
async def test_a_trunk_entry_being_built_from_a_base_is_linked_by_no_read(monkeypatch) -> None:
    async def no_head(org, namespace):
        return ""  # a seeding namespace has no `git_head`

    async def never_read(*args, **kwargs):
        raise AssertionError("a namespace holding copied, unpublished rows was read")

    monkeypatch.setattr(code_links.code, "indexed_head", no_head)
    monkeypatch.setattr(code_links.code, "candidates", never_read)
    monkeypatch.setattr(code_links.code, "live_paths", never_read)
    memory = {
        "org": "o",
        "namespace": "agent",
        "mid": "m1",
        "memory_key": "k",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "inputs": "h",
        "files": ["src/base_only.py"],
        "value": "see `base_only_fn` in src/base_only.py",
    }
    rows, gone = await code_links._link("o", "main", [memory], {}, None)
    assert [(r["qualified_name"], r["state"]) for r in rows] == [
        (code_links.AWAITING_INDEX, "pending")
    ]
    assert gone == []
