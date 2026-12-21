"""What `loom restore-carry apply` scrubs of a redacted version a restored copy does not
hold (`curation.scrub_absent_version`): what `memory.redact` takes by the key or by the
text, against the copy's live head, counted without writing in a dry run."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.code.domain.index import repos
from server.memory.app import curation, link_suggestions

KEY = ("acme", "shop", "a", "u", "-", "k")
SHA = "c" * 64
MID = "33333333-3333-3333-3333-333333333333"


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The copy: no live head of the key, a search row of the version's text, a shared copy
    promoted from the key holding it, and a suggestion bound to it."""
    seen: dict[str, Any] = {"head": None, "rows": 1, "shared": (True, {"k-shared"})}
    seen |= {"derived": [], "runs": [], "copies": [], "held": [], "dropped": []}

    async def get_by_key(identity: Any, memory_key: str, **_: Any) -> Any:
        return seen["head"]

    async def scrubs(*key: Any, **kwargs: Any) -> list[str]:
        seen["derived"].append((key, kwargs))
        return ["the key's scrubs"]

    async def run(scrubs: list[str], *, apply: bool) -> dict[str, int]:
        seen["runs"].append((scrubs, apply))
        return {"loom.memory_embeddings": seen["rows"], "loom.memory_chunks": 0}

    async def copies(org: str, key: Any, sha: str, head: Any, *, apply: bool) -> Any:
        seen["copies"].append((key, sha, head, apply))
        return seen["shared"]

    async def held(*args: Any) -> bool:
        seen["held"].append(args)
        return True

    async def dropped(*args: Any) -> int:
        seen["dropped"].append(args)
        return 1

    async def no_inputs(org: str, head: Any) -> str:
        return ""

    async def no_kept(*_: Any) -> None:
        return None

    monkeypatch.setattr(repos, "require_registry_read", lambda: None)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", scrubs)
    monkeypatch.setattr(memory_repo, "run_scrubs", run)
    monkeypatch.setattr(memory_repo, "next_version", lambda: 99)
    monkeypatch.setattr(curation, "_scrub_shared_copies", copies)
    monkeypatch.setattr(curation, "_live_link_inputs", no_inputs)
    monkeypatch.setattr(curation, "_kept_set_chunks", no_kept)
    monkeypatch.setattr(link_suggestions, "redacted_held", held)
    monkeypatch.setattr(link_suggestions, "scrub_redacted", dropped)
    return seen


async def _scrub(apply: bool, **flags: bool) -> tuple[bool, set[str]]:
    return await curation.scrub_absent_version("acme", KEY, MID, SHA, apply=apply, **flags)


@pytest.mark.parametrize("apply", [False, True])
async def test_the_key_and_text_select_the_rows_against_the_copy_s_head(
    seen: dict[str, Any], apply: bool
) -> None:
    """With no live head every row of the key that holds text is stale, and the version's
    hash names its own; a dry run counts each and writes nothing."""
    assert await _scrub(apply) == (True, {"k-shared"})
    ((key, kwargs),) = seen["derived"]
    assert key == KEY and kwargs["redacted_sha"] == SHA and kwargs["through"] == 99
    assert (kwargs["head_live"], kwargs["live_sha"]) == (False, "")
    assert seen["runs"] == [(["the key's scrubs"], apply)]
    assert seen["copies"] == [(KEY, SHA, None, apply)]
    assert seen["held"] == [("acme", "shop", "k", MID, SHA)]
    assert seen["dropped"] == (seen["held"] if apply else [])


async def test_a_head_holding_the_text_keeps_its_copies_and_suggestions(
    seen: dict[str, Any],
) -> None:
    """The copy's head serves the version's text: its search rows are the head's, and the
    shared copies and suggestions of the text stay, as `memory.redact` leaves them."""
    seen["head"] = SimpleNamespace(content_sha256=SHA, redacted_at=None)
    seen["shared"], seen["rows"] = (False, set()), 0
    assert await _scrub(True) == (False, set())
    ((_, kwargs),) = seen["derived"]
    assert (kwargs["head_live"], kwargs["live_sha"]) == (True, SHA)
    assert seen["copies"][0][2] is seen["head"] and seen["held"] == []


async def test_a_scrubbed_head_is_no_live_head(seen: dict[str, Any]) -> None:
    seen["head"] = SimpleNamespace(content_sha256=SHA, redacted_at="2000-01-01")
    assert await _scrub(False) == (True, {"k-shared"})
    assert seen["derived"][0][1]["head_live"] is False and seen["held"]


async def test_what_an_earlier_entry_took_is_not_read_again(seen: dict[str, Any]) -> None:
    flags = {"derived": False, "shared": False, "suggestions": False}
    assert await _scrub(True, **flags) == (False, set())
    assert seen["derived"] == seen["runs"] == seen["copies"] == seen["held"] == []
