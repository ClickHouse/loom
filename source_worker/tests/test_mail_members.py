"""A mirrored mail source's member check as the worker runs it: each mapped mailbox's
delegates or members read with its evidence, the last commit's report of them, each
thread put with its mailbox's list, the put statuses that leave a thread for the next
pass, and the `outside_bodies` terms word sent only to a server that reads it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker import email_thread, sync
from loom_source_worker.conformance import spec
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import ReadsMailboxMembers, ToolResult
from test_mail_evidence import LIST, SHARED, USER, _Directory, _mapping
from test_sync_engine import _NO_COUNTS, _Backend, _ok, _Server, _turn, _Upstream

_CASES = json.loads((Path(__file__).parent / "fixtures" / "members_sha256_cases.json").read_text())[
    "cases"
]
HELP = "help@example.com"
ANA, BEN = "ana@example.com", "ben@example.com"
_FEATURES = [email_thread.FEATURE, sync.MAIL_SOURCES, sync.ACCESS_LISTS, email_thread.MAIL_TERMS]


@pytest.mark.parametrize("case", _CASES, ids=[str(n) for n in range(len(_CASES))])
def test_the_member_hash_is_the_one_the_server_computes(case: dict[str, Any]) -> None:
    """Fails when the worker hashes a member list otherwise than the server's case file
    says, which would fail every thread's check as `access_mismatch`."""
    assert email_thread.members_sha256(case["emails"]) == case["members_sha256"]


def test_a_report_names_no_member() -> None:
    """Fails when a commit's member report carries an address, or reports a listing that
    was not complete with a hash."""
    assert email_thread.member_report(HELP, (ANA, BEN)) == {
        "address": HELP,
        "members_sha256": email_thread.members_sha256([ANA, BEN]),
        "members_n": 2,
        "complete": True,
    }
    assert email_thread.member_report(HELP, None) == {
        "address": HELP,
        "members_sha256": "",
        "members_n": 0,
        "complete": False,
    }


# ---- the mapping and the reader ----


def test_a_member_address_path_goes_with_its_members_path() -> None:
    """Fails when a mapping names where a member's address sits without naming where the
    members are."""
    with pytest.raises(ValueError, match="member_address_path"):
        load(json.dumps(_mapping(member_address_path=["mail"])).encode())
    named = load(
        json.dumps(_mapping(members_path=["people"], member_address_path=["mail"])).encode()
    )
    assert named.mailboxes is not None and named.mailboxes.members_path == ("people",)


async def test_the_reader_reads_each_mailbox_s_members_with_its_evidence() -> None:
    """Fails when the reader calls the upstream again for the members, keeps an address
    as listed, names one twice, or reads a listing with an entry that is no address, or
    a mailbox whose read failed, as complete."""
    upstream = _Directory()
    people = [{"mail": "Ana@Example.com"}, {"mail": BEN}, {"mail": ANA}]
    upstream.records[SHARED] = {**upstream.records[SHARED], "people": people}
    # A nested group is no address: the listing is not complete.
    upstream.records[LIST] = {**upstream.records[LIST], "people": [{"mail": ANA}, {"id": 7}]}
    raw = _mapping(members_path=["people"], member_address_path=["mail"])
    reader = mcp_reader(load(json.dumps(raw).encode()), upstream, items=["x"], scope="")
    assert isinstance(reader, ReadsMailboxMembers)
    assert reader.mailbox_members() == {}

    await reader.mailbox_evidence(deadline=asyncio.get_running_loop().time() + 30)

    assert reader.mailbox_members() == {SHARED: (ANA, BEN), LIST: None, USER: None}
    assert [c["address"] for c in upstream.calls] == [SHARED, LIST, USER]
    # A mapping that names no members path reads every listing as not complete.
    reader = mcp_reader(load(json.dumps(_mapping()).encode()), upstream, items=["x"], scope="")
    await reader.mailbox_evidence(deadline=asyncio.get_running_loop().time() + 30)
    assert reader.mailbox_members() == dict.fromkeys((SHARED, LIST, USER))


# ---- the turn ----


class _Mailbox(_Upstream):
    """A reader of one thread from HELP that lists the mailbox's members with its
    evidence: `members`, or None for a listing that was not complete."""

    def __init__(self, *members: str, complete: bool = True) -> None:
        super().__init__({"t1": json.dumps({"messages": []})})
        self.mime_type = email_thread.MEDIA_TYPE
        self.mailboxes = {"t1": HELP}
        self.members: tuple[str, ...] | None = members if complete else None

    async def mailbox_evidence(self, *, deadline: float) -> list[dict[str, Any]]:
        evidence = {"type": "shared", "converted_from": "", "credential_scope": "mailboxes"}
        return [{"address": HELP, **evidence}]

    def mailbox_members(self) -> dict[str, tuple[str, ...] | None]:
        return {HELP: self.members}


class _Checking(_Server):
    """A mirrored mail source's server: it stores a thread only when its list hashes as
    the mailbox's latest member report, when that listing was complete, whose hash
    `reported` holds (None for no report or an incomplete listing), and each done
    commit's report replaces it."""

    def __init__(self, reported: str | None, features: list[str] | None = None) -> None:
        super().__init__()
        self.features = list(_FEATURES if features is None else features)
        self.access = "mirrored"
        self.mailboxes = [{"address": HELP, "withheld": ""}]
        self.reported = reported

    def _put(self, arguments: dict[str, Any], *, whole: bool = False) -> ToolResult:
        listed = arguments.get("access")
        if not self._lost(arguments) and listed is not None:
            if self.reported is None:
                return _ok({"status": email_thread.MEMBERS_UNKNOWN, "source_uri": ""})
            if email_thread.members_sha256(listed["emails"]) != self.reported:
                return _ok({"status": email_thread.ACCESS_MISMATCH, "source_uri": ""})
        return super()._put(arguments, whole=whole)

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._commit(arguments)
        for report in arguments.get("mailbox_members") or []:
            if report["address"] == HELP:
                self.reported = report["members_sha256"] if report["complete"] else None
        return answer


async def test_a_removed_delegate_s_threads_are_written_again_on_the_next_pass() -> None:
    """Fails when a thread is put with any list but its mailbox's members as this turn
    read them, when an `access_mismatch` ends the turn, counts as uploaded or replaces
    the stored copy, when the last commit leaves out the new report, or when the next
    pass does not send the thread again and store it under the new list."""
    # The server holds the last pass's report of ana and ben, and the thread as it was
    # stored then; ben is no delegate now, and the thread has a new message.
    server, upstream = _Checking(email_thread.members_sha256([ANA, BEN])), _Mailbox(ANA)
    server.hold("t1", "r-before", "the thread before its new message")

    report = await _turn(server, upstream)

    assert report.outcome == "done"
    assert server.copies["t1"]["revision"] == "r-before"
    [put] = server.sent("put")
    assert put["access"]["emails"] == [ANA] and put["access"]["checked_at"]
    assert report.counts == {**_NO_COUNTS, "listed": 1, email_thread.ACCESS_MISMATCH: 1}
    assert server.commits[-1]["mailbox_members"] == [email_thread.member_report(HELP, (ANA,))]
    assert server.reported == email_thread.members_sha256([ANA])

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 1, "uploaded": 1}
    assert server.copies["t1"]["revision"] == upstream.revision("t1")
    assert server.sent("put")[-1]["access"]["emails"] == [ANA]


async def test_a_thread_of_a_mailbox_with_no_report_yet_is_written_on_the_next_pass() -> None:
    """Fails when `mailbox_members_unknown` ends the turn or is counted otherwise, or the
    next pass, after the commit that reported the members, does not store the thread."""
    server, upstream = _Checking(None), _Mailbox(ANA, BEN)

    report = await _turn(server, upstream)

    assert report.outcome == "done" and server.copies == {}
    assert report.counts == {**_NO_COUNTS, "listed": 1, email_thread.MEMBERS_UNKNOWN: 1}

    report = await _turn(server, upstream)

    assert report.counts == {**_NO_COUNTS, "listed": 1, "uploaded": 1}
    assert sorted(server.copies) == ["t1"]


async def test_a_listing_that_was_not_complete_sends_no_thread() -> None:
    """Fails when a thread of a mailbox whose members were not all read is uploaded, with
    or without a list, is counted other than `mailbox_members_unknown`, or the commit
    reports that listing with a hash."""
    server, upstream = _Checking(None), _Mailbox(complete=False)

    report = await _turn(server, upstream)

    assert report.outcome == "done" and server.uploaded() == []
    assert report.counts == {**_NO_COUNTS, "listed": 1, email_thread.MEMBERS_UNKNOWN: 1}
    assert server.commits[-1]["mailbox_members"] == [email_thread.member_report(HELP, None)]


async def test_a_server_before_the_member_check_is_sent_no_member_report() -> None:
    """Fails when a claim that does not list `mail_terms` gets a member report, which the
    release before refuses the whole commit for, or a thread put with the members."""
    server = _Checking(None, features=[f for f in _FEATURES if f != email_thread.MAIL_TERMS])

    await _turn(server, _Mailbox(ANA))

    assert not any("mailbox_members" in commit for commit in server.commits)
    assert "access" not in server.sent("put")[0]


class _Declaring(_Backend):
    """A backend whose spec declares `contract`."""

    def __init__(self, contract: dict[str, Any]) -> None:
        super().__init__(_Upstream({"a": "text a"}))
        self.contract = contract

    def declared_contract(self, binding: SyncBinding) -> dict[str, Any]:  # type: ignore[override]
        return self.contract


@pytest.mark.parametrize("reads_terms", [True, False], ids=["mail_terms", "the release before"])
async def test_the_outside_bodies_word_goes_only_to_a_server_that_reads_it(
    reads_terms: bool,
) -> None:
    """Fails when a declared contract's `outside_bodies` reaches a server that does not
    list `mail_terms`, whose closed terms refuse the whole commit, or is left out for
    one that does."""
    declared = {
        "data_sets": [{"name": "threads", "words": ["listing"]}],
        "lag_bounds": {"content_s": 600},
        "terms": {"storage": "allowed", "outside_bodies": "deny"},
        "credential_mode": "service",
    }
    contract = spec.Contract.model_validate_json(json.dumps(declared)).wire()
    server = _Server()
    server.features = [sync.CONTRACT_DECLARED] + ([email_thread.MAIL_TERMS] if reads_terms else [])

    report = await _turn(server, _Declaring(contract))

    assert report.outcome == "done"
    *earlier, last = server.commits
    assert last["done"] and not any("contract" in commit for commit in earlier)
    terms = {"storage": "allowed", "note": ""}
    assert last["contract"] == {
        **contract,
        "terms": terms | ({"outside_bodies": "deny"} if reads_terms else {}),
    }
