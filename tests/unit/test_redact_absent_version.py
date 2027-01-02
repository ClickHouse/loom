"""What `loom restore-carry apply` scrubs of a redacted version a restored copy does not
hold (`curation.scrub_absent_version`): what `memory.redact` takes by the key or by the
text, against the copy's live head, counted without writing in a dry run."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.code.domain.index import repos
from server.core import namespace_write_marks
from server.core.hashing import sha256_value
from server.memory.app import curation, link_suggestions
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store.redaction import SharedCopy

KEY = ("acme", "shop", "a", "u", "-", "k")
SECRET = {"note": "the vault code is 4417"}
SHA = sha256_value(SECRET)
MID = "33333333-3333-3333-3333-333333333333"
# A value long enough that memory.set writes chunks of it.
LONG = " ".join(f"line {i} of the older head" for i in range(200))


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The copy: no live head of the key, a search row of the version's text, a shared copy
    promoted from the key holding it, and a suggestion bound to it."""
    seen: dict[str, Any] = {"head": None, "rows": 1, "others": [], "shared_rows": 1}
    seen["copies"] = [SharedCopy("k-shared", 4, 0, json.dumps(SECRET))]
    seen |= {"derived": [], "runs": [], "read": [], "scrubbed": [], "held": [], "dropped": []}
    seen["reemitted"], seen["facts"], seen["stated"] = [], [], 0

    async def get_by_key(identity: Any, memory_key: str, **_: Any) -> Any:
        return seen["head"]

    async def scrubs(*key: Any, **kwargs: Any) -> list[str]:
        seen["derived"].append((key, kwargs))
        return ["the key's scrubs"]

    async def run(scrubs: list[str], *, apply: bool) -> dict[str, int]:
        seen["runs"].append((scrubs, apply))
        return {"loom.memory_embeddings": seen["rows"], "loom.memory_chunks": 0}

    async def served(org: str, namespace: str, key: str, **_: Any) -> list[dict[str, Any]]:
        return seen["others"]

    async def chunk_count(*_: Any, **__: Any) -> int:
        return 0

    async def shared_copies(org: str, namespace: str, source: str) -> list[SharedCopy]:
        seen["read"].append(source)
        return seen["copies"]

    async def key_versions(org: str, keys: Any) -> dict[tuple[str, str], list[int]]:
        return {}

    async def newest_versions(org: str, namespace: str, keys: Any) -> dict[str, int]:
        return {c.memory_key: c.version for c in seen["copies"] if c.memory_key in keys}

    async def scrub_copies(
        org: str, namespace: str, source: str, copies: Any, *, apply: bool
    ) -> dict[str, int]:
        # The copies' search rows, then their values, as `scrub_shared_copies` counts them.
        held = {"loom.memory_embeddings": seen["shared_rows"]}
        held["loom.shared"] = sum(c.value != REDACTED_VALUE for c in copies)
        if apply and any(held.values()):
            seen["scrubbed"].append([c.memory_key for c in copies])
            seen["copies"] = [c._replace(value=REDACTED_VALUE) for c in seen["copies"]]
            seen["shared_rows"] = 0
        return held

    async def bump(*_: Any) -> None:
        return None

    async def held(*args: Any) -> bool:
        seen["held"].append(args)
        return True

    async def dropped(*args: Any) -> int:
        seen["dropped"].append(args)
        return 1

    async def no_inputs(org: str, head: Any) -> str:
        return ""

    async def facts(key: Any, sha: str, *, apply: bool) -> int:
        seen["facts"].append((key, sha, apply))
        return seen["stated"]

    async def reemit(key: Any, head: Any, *, apply: bool) -> bool:
        seen["reemitted"].append((key, head, apply))
        return False

    monkeypatch.setattr(repos, "require_registry_read", lambda: None)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", get_by_key)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", scrubs)
    monkeypatch.setattr(memory_repo, "run_scrubs", run)
    monkeypatch.setattr(memory_repo, "next_version", lambda: 99)
    monkeypatch.setattr(memory_repo, "served_key_rows", served)
    monkeypatch.setattr(memory_repo, "set_chunk_count", chunk_count)
    monkeypatch.setattr(memory_repo, "shared_copies", shared_copies)
    monkeypatch.setattr(memory_repo, "shared_key_versions", key_versions)
    monkeypatch.setattr(memory_repo, "newest_shared_versions", newest_versions)
    monkeypatch.setattr(memory_repo, "scrub_shared_copies", scrub_copies)
    monkeypatch.setattr(memory_repo, "reemit_head_terms", reemit)
    monkeypatch.setattr(memory_repo, "purge_derived_facts", facts)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    monkeypatch.setattr(curation, "_live_link_inputs", no_inputs)
    monkeypatch.setattr(link_suggestions, "redacted_held", held)
    monkeypatch.setattr(link_suggestions, "scrub_redacted", dropped)
    return seen


async def _scrub(apply: bool, **flags: Any) -> tuple[bool, set[str]]:
    return await curation.scrub_absent_version(KEY, MID, SHA, apply=apply, **flags)


def _head(value: Any, memory_type: str = "semantic") -> Any:
    return SimpleNamespace(
        value=value,
        memory_type=memory_type,
        content_sha256=sha256_value(value),
        redacted_at=None,
        entities=["vault"],
        tags=["ops"],
        files=[],
        concepts=[],
    )


@pytest.mark.parametrize("apply", [False, True])
async def test_the_key_and_text_select_the_rows_against_the_copy_s_head(
    seen: dict[str, Any], apply: bool
) -> None:
    """With no live head every row of the key that holds text is stale, no memory.set
    chunk is a head's, and the version's hash names its own rows; a dry run counts each
    and writes nothing."""
    assert await _scrub(apply) == (True, {"k-shared"})
    ((key, kwargs),) = seen["derived"]
    assert key == KEY and kwargs["redacted_sha"] == SHA and kwargs["through"] == 99
    assert (kwargs["head_live"], kwargs["live_sha"], kwargs["set_chunks_kept"]) == (
        False,
        "",
        [],
    )
    assert seen["runs"] == [(["the key's scrubs"], apply)]
    assert seen["scrubbed"] == ([["k-shared"]] if apply else [])
    assert seen["held"] == [("acme", "shop", "k", MID, SHA)]
    assert seen["dropped"] == (seen["held"] if apply else [])


async def test_a_memory_set_chunk_is_judged_by_the_copy_s_heads(seen: dict[str, Any]) -> None:
    """The chunks the copy holds live may be a later write's, which the backup copied after
    the memory tables: those kept are the ones the copy's heads write, its own head's and
    those of the key's rows under the other identities."""
    seen["head"] = _head(LONG)
    other = " ".join(f"line {i} of another user's head" for i in range(200))
    seen["others"] = [{"value": json.dumps(other), "memory_type": "semantic"}]
    await _scrub(False)
    kept = seen["derived"][0][1]["set_chunks_kept"]
    written = set_chunk_identities(LONG, "semantic", "k") | set_chunk_identities(
        other, "semantic", "k"
    )
    assert kept == sorted({sha for _, sha in written}) and kept


async def test_a_second_apply_writes_no_copy_an_earlier_one_scrubbed(
    seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's shared copies hold the redacted marker once an apply scrubbed them: they
    are matched, their keys' caches checked, and not written again."""
    assert await _scrub(True) == (True, {"k-shared"})
    seen["rows"] = 0

    async def none_held(*args: Any) -> bool:
        return False

    monkeypatch.setattr(link_suggestions, "redacted_held", none_held)
    assert await _scrub(True) == (False, {"k-shared"})
    assert seen["scrubbed"] == [["k-shared"]]


async def test_a_scrubbed_copy_s_search_row_is_still_purged(seen: dict[str, Any]) -> None:
    """The backup copied the shared copies after the store scrubbed them, and their search
    rows before: a copy holds the marker, its search row the text, which search serves."""
    seen["copies"] = [SharedCopy("k-shared", 4, 0, REDACTED_VALUE)]
    assert await _scrub(False) == (True, {"k-shared"}) and seen["scrubbed"] == []
    assert await _scrub(True) == (True, {"k-shared"}) and seen["scrubbed"] == [["k-shared"]]


async def test_a_head_holding_the_text_keeps_its_copies_and_suggestions(
    seen: dict[str, Any],
) -> None:
    """The copy's head serves the version's text: its search rows are the head's, and the
    shared copies and suggestions of the text stay, as `memory.redact` leaves them."""
    seen["head"], seen["rows"] = _head(SECRET), 0
    assert await _scrub(True) == (False, set())
    ((_, kwargs),) = seen["derived"]
    assert (kwargs["head_live"], kwargs["live_sha"]) == (True, SHA)
    # A search row of the text that names what the head does not takes the head's terms.
    assert seen["reemitted"] == [(KEY, seen["head"], True)]
    assert seen["read"] == seen["scrubbed"] == seen["held"] == []


async def test_a_scrubbed_head_is_no_live_head(seen: dict[str, Any]) -> None:
    seen["head"] = _head(SECRET)
    seen["head"].redacted_at = "2000-01-01"
    assert await _scrub(False) == (True, {"k-shared"})
    assert seen["derived"][0][1]["head_live"] is False and seen["held"]


@pytest.mark.parametrize("apply", [False, True])
async def test_the_facts_stated_beside_the_text_go_unless_the_head_holds_it(
    seen: dict[str, Any], apply: bool
) -> None:
    """A redaction deletes the facts stated beside the version's text on its key, and keeps
    them while the head holds that text. Fails when the scrub leaves them, reports none for a
    key that holds nothing else of the text, or takes the head's."""
    seen["rows"], seen["copies"], seen["stated"] = 0, [], 2
    only = {"derived": False, "shared": False, "suggestions": False}
    assert await _scrub(apply, **only) == (True, set())
    assert seen["facts"] == [(KEY, SHA, apply)]
    assert await _scrub(apply, **only, operands=False) == (False, set())
    seen["head"] = _head(SECRET)
    assert await _scrub(apply, **only) == (False, set())
    assert len(seen["facts"]) == 1


async def test_what_an_earlier_entry_took_is_not_read_again(seen: dict[str, Any]) -> None:
    """An earlier entry of the run scrubbed the key's derived rows: this one, of another
    text, reads only the copies and suggestions of its own."""
    assert await _scrub(True, derived=False) == (True, {"k-shared"})
    assert seen["derived"] == seen["runs"] == []
    assert seen["scrubbed"] == [["k-shared"]] and seen["dropped"]


async def test_a_copy_the_store_scrubbed_is_purged_where_the_copy_holds_no_row_of_it(
    seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backup copied the shared tables before the promotion and the search rows after
    it: the copy holds no shared copy, and the record names the one the store scrubbed. It
    is taken as scrubbed, by its key, version and next shared version, and a copy the copy
    holds is read from the copy instead. Each names the version of its key the copy
    serves."""
    seen["copies"] = []
    carried = [("k-carried", 2, 6), ("k-shared", 4, 0)]
    assert await _scrub(False, shared_carried=carried) == (True, {"k-carried", "k-shared"})
    seen["copies"] = [SharedCopy("k-shared", 4, 0, json.dumps(SECRET))]
    taken: list[list[SharedCopy]] = []

    async def scrub_copies(
        org: str, namespace: str, source: str, copies: Any, *, apply: bool
    ) -> dict[str, int]:
        taken.append(list(copies))
        return {"loom.memory_embeddings": 1}

    monkeypatch.setattr(memory_repo, "scrub_shared_copies", scrub_copies)
    assert await _scrub(True, shared_carried=carried) == (True, {"k-carried", "k-shared"})
    assert taken == [
        [
            SharedCopy("k-shared", 4, 0, json.dumps(SECRET), newest=4),
            SharedCopy("k-carried", 2, 6, REDACTED_VALUE, newest=0),
        ]
    ]


async def test_a_copy_the_copy_holds_is_read_from_it_with_the_store_s_bound(
    seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A carried copy the copy holds of other text, another version's, is that version's
    to scrub, not this one's; one that holds this text keeps the store's next shared
    version, which a later promotion the copy lacks moved, so that promotion's search row
    stays."""
    other = SharedCopy("k-other", 1, 0, json.dumps({"note": "another text"}))
    seen["copies"] = [SharedCopy("k-shared", 4, 0, json.dumps(SECRET)), other]
    taken: list[list[SharedCopy]] = []

    async def scrub_copies(
        org: str, namespace: str, source: str, copies: Any, *, apply: bool
    ) -> dict[str, int]:
        taken.append(list(copies))
        return {"loom.memory_embeddings": 1}

    monkeypatch.setattr(memory_repo, "scrub_shared_copies", scrub_copies)
    carried = [("k-shared", 4, 9), ("k-other", 1, 0)]
    assert await _scrub(False, shared_carried=carried) == (True, {"k-shared"})
    assert taken == [[SharedCopy("k-shared", 4, 9, json.dumps(SECRET), newest=4)]]


async def test_a_copy_an_earlier_entry_took_keeps_the_store_s_bound(
    seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier entry of the key took the copy the store scrubbed, which the copy now
    holds scrubbed, and lacks the later promotion that bounds it: a later entry, of another
    text, matches it by its marker and keeps the store's next shared version, so that
    promotion's search row stays, and names no copy taken."""
    seen["copies"] = [SharedCopy("k-shared", 4, 0, REDACTED_VALUE)]
    taken: list[list[SharedCopy]] = []

    async def scrub_copies(
        org: str, namespace: str, source: str, copies: Any, *, apply: bool
    ) -> dict[str, int]:
        taken.append(list(copies))
        return {"loom.memory_embeddings": 0}

    monkeypatch.setattr(memory_repo, "scrub_shared_copies", scrub_copies)
    used: set[tuple[str, int]] = set()
    bounds = [("k-shared", 4, 9)]
    await _scrub(True, shared_carried=[], shared_bounds=bounds, shared_used=used)
    assert taken == [[SharedCopy("k-shared", 4, 9, REDACTED_VALUE, newest=4)]]
    assert used == set()


async def test_only_the_carried_copies_the_scrub_takes_are_named_taken(
    seen: dict[str, Any],
) -> None:
    """The scrub names the carried copies it takes: one the copy holds no row of, and one
    it matches by text; not one the copy holds of another text. The same when the copy's
    head holds the text: the head stays, and the store's redaction scrubbed the copies the
    record names whatever a restored copy's head holds."""
    other = SharedCopy("k-other", 1, 0, json.dumps({"note": "another text"}))
    seen["copies"] = [SharedCopy("k-shared", 4, 0, json.dumps(SECRET)), other]
    carried = [("k-shared", 4, 9), ("k-other", 1, 0), ("k-carried", 2, 6)]
    used: set[tuple[str, int]] = set()
    await _scrub(False, shared_carried=carried, shared_used=used)
    assert used == {("k-shared", 4), ("k-carried", 2)}
    seen["head"], used = _head(SECRET), set()
    await _scrub(False, shared_carried=carried, shared_used=used)
    assert used == {("k-shared", 4), ("k-carried", 2)}
    assert len(seen["held"]) == 1  # the suggestions of the head's text are not read


async def test_a_copy_of_the_text_promoted_past_the_redaction_stays(
    seen: dict[str, Any],
) -> None:
    """The record names no copy of the key: a copy of the text whose version stamp is past
    the redaction's time and the clocks' bound was promoted since, which the store's
    redaction left, and one at or below it goes."""
    args = {"derived": False, "suggestions": False}
    assert await _scrub(True, **args, shared_promoted_by=3) == (False, set())
    assert seen["scrubbed"] == []
    assert await _scrub(True, **args, shared_promoted_by=4) == (True, {"k-shared"})
    assert seen["scrubbed"] == [["k-shared"]]
