"""memory.list's instruction-file filters against a running server: a pasted marker finds its
memory in the listed namespace, the `declined` state leaves out an undone decline, a poll
under a state lists what a sync changed, and the refs ride entries the dashboard projects
without naming them.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_instructions import AGENT, _marker, _ok, _post, _Repo

# The fields the dashboard's Memories page names (frontend LIVE_LIST_FIELDS, in part).
PAGE_FIELDS = ["memory_key", "value", "tags"]


def _list(repo: _Repo, namespace: str, **filters: Any) -> list[dict[str, Any]]:
    body = {"org": repo.org, "namespace": namespace, "agent": AGENT} | filters
    return list(_ok(repo.base, repo.admin, "memory.list", body)["entries"])


def _keys(entries: list[dict[str, Any]]) -> list[str]:
    return [e["memory_key"] for e in entries]


def test_marker_filter(control_plane_url: str, mint_test_token: Any) -> None:
    org, tag = unique_org("list-marker"), uuid.uuid4().hex[:6]
    ns, other = f"app-{tag}", f"other-{tag}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    mine = _marker(repo.remember(ns, "conventions/format"))
    repo.remember(ns, "conventions/lint")
    elsewhere = _marker(repo.remember(other, "conventions/format"))

    # Under the Postgres memory authority the list reads ClickHouse's copy, which can lag
    # a write by seconds.
    for _ in range(30):
        if found := _keys(_list(repo, ns, marker=mine)):
            break
        time.sleep(1)
    assert found == ["conventions/format"]
    assert _list(repo, ns, marker=elsewhere) == []
    assert _list(repo, ns, marker="loom:0123456789ab.01234567") == []
    body = {"org": org, "namespace": ns, "agent": AGENT, "marker": "loom:0123"}
    assert _post(control_plane_url, repo.admin, "memory.list", body).status_code == 422


def test_instruction_state_skips_undone_declines(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("list-declined"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    written = repo.remember(ns, "conventions/format")
    marker = _marker(written)
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [marker])
    assert _keys(_list(repo, ns, instruction_state="present")) == ["conventions/format"]

    # The line gone from a later commit: the ref is declined.
    assert repo.sync(writer, [ns], [])["declined"] == 1
    assert _keys(_list(repo, ns, instruction_state="declined")) == ["conventions/format"]
    assert _list(repo, ns, instruction_state="present") == []

    undo = {"org": org, "repo": repo.tag, "namespaces": [ns], "undeclined": [marker[5:17]]}
    assert _ok(control_plane_url, writer, "memory.instructions_sync", undo)["undeclined"] == 1
    assert _list(repo, ns, instruction_state="declined") == []


# Five rules that say different things, so none is judged a duplicate of another and
# left out of a list.
_RULES = {
    "conventions/commits": "Sign off every commit.",
    "conventions/format": "Run the formatter before each commit.",
    "conventions/migrations": "Number a migration and never edit one that shipped.",
    "conventions/reviews": "Ask for a review before a merge.",
    "conventions/tests": "Write the failing test before the fix.",
}


def _sync_one_more(repo: _Repo, token: str, namespace: str, markers: list[str]) -> None:
    """Sync `markers`, the last of which no earlier sync carried, until the answer counts
    it: `present` counts the refs a call wrote, so the lines an earlier sync carried add
    nothing to it, and under the Postgres memory authority the lookup reads ClickHouse's
    copy of the memory, which can lag a write by seconds."""
    for _ in range(30):
        if repo.sync(token, [namespace], markers)["present"] == 1:
            return
        time.sleep(1)
    pytest.fail("the marker never resolved")


def test_a_poll_under_instruction_state_lists_what_a_sync_changed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A sync writes the refs and no version of the namespace, so a `known_version` poll
    under `instruction_state` is answered with the list as the sync left it, where the
    same poll with no filter is answered `unchanged`."""
    org, ns = unique_org("list-poll"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    keys = sorted(_RULES)
    markers = [_marker(repo.remember(ns, key, value=_RULES[key])) for key in keys]
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], markers[:1])
    plain = {"org": org, "namespace": ns, "agent": AGENT}
    in_file = plain | {"instruction_state": "present"}

    # A round: the list, a sync that carries one line more, the poll, then the same poll
    # with no filter. A write's verdict can land on its row after the write answered and
    # move the namespace's version, so a round whose last read is not `unchanged` proves
    # nothing and the next one adds the next line.
    for carried in range(2, len(keys) + 1):
        listed = _ok(control_plane_url, repo.admin, "memory.list", in_file)
        known = listed["namespace_version"]
        assert sorted(_keys(listed["entries"])) == keys[: carried - 1]
        _sync_one_more(repo, writer, ns, markers[:carried])
        polled = in_file | {"known_version": known}
        poll = _ok(control_plane_url, repo.admin, "memory.list", polled)
        unfiltered = plain | {"known_version": known}
        stood = _ok(control_plane_url, repo.admin, "memory.list", unfiltered)
        if stood.get("unchanged"):
            break
        time.sleep(1)
    else:
        pytest.fail("the namespace's version moved in every round")
    # The version stood from the list to the last read, across the sync and the poll.
    assert stood["entries"] == [] and stood["namespace_version"] == known
    assert not poll.get("unchanged")
    assert sorted(_keys(poll["entries"])) == keys[:carried]
    assert (poll["total"], poll["namespace_version"]) == (carried, known)


def test_refs_ride_projected_entries(control_plane_url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("list-refs"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    carried = repo.remember(ns, "conventions/format")
    repo.remember(ns, "conventions/lint")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [_marker(carried)])

    by_key = {e["memory_key"]: e for e in _list(repo, ns, fields=PAGE_FIELDS)}
    [ref] = by_key["conventions/format"]["instruction_refs"]
    assert (ref["repo"], ref["path"], ref["state"], ref["current"]) == (
        repo.tag,
        "AGENTS.md",
        "present",
        True,
    )
    assert "instruction_refs" not in by_key["conventions/lint"]
