"""A document source's access rule (`domain.access_rule`): the policy each registry row
answers, and that no policy names a reader the permission check refuses."""

from __future__ import annotations

import dataclasses
import itertools
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.knowledge.app import source_access, source_sync, source_sync_mirror
from server.knowledge.domain import access_list, source_crawl
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.sources import AccessRule, KnowledgeSource, access_rule
from server.settings import settings
from tests.unit.principals import acting_as, principal

_MIRROR = "acl-" + "a" * 24
_SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# Every kind and mode whose copies the sync writes into a mirror (`mirror_synced`).
_MIRRORED = [
    ("gdrive", "shared"),
    ("gdrive", "connected"),
    ("gdrive", "crawl"),
    ("notion", "connected"),
    ("linear", "connected"),
]
_SWITCHES = list(itertools.product([True, False], repeat=2))


def _source(
    kind: str, mode: str = "shared", access: str = "namespace", **kw: Any
) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="plans",
        kind=kind,
        source_id=_SOURCE_ID,
        credential_mode=mode,
        access=access,
        owner_subject="owner" if mode == "connected" else "",
        mirror=_MIRROR if access == domain.MIRRORED_ACCESS else "",
        **kw,
    )


def _mirrored(kind: str, mode: str) -> KnowledgeSource:
    return _source(kind, mode, domain.MIRRORED_ACCESS)


@pytest.mark.parametrize("kind", domain.KINDS)
def test_a_shared_credential_source_is_read_by_every_reader(kind: str) -> None:
    for auth_on, mirrors_on in _SWITCHES:
        rule = access_rule(_source(kind), auth_on=auth_on, mirrors_on=mirrors_on)
        # Neither switch stops a namespace's own documents, and no limit narrows them.
        assert rule == AccessRule(domain.POLICY_COLLECTION_WIDE, stores_copy=True)


async def _written(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource, turn_list: AccessList
) -> AccessList:
    """The permission list `write_document` hands the upsert for a turn's `turn_list`."""
    seen: list[AccessList] = []

    async def free(_src: KnowledgeSource, _uri: str) -> bool:
        return True

    async def upsert(_request: Any, *, permissions: AccessList, commit_guard: Any = None) -> None:
        seen.append(permissions)

    monkeypatch.setattr(source_sync, "_may_write", free)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    wrote = await source_sync.write_document(
        src,
        {"id": "file-1", "name": "Plan"},
        "https://store.example/file-1",
        "text",
        ingested_format="text",
        permissions=turn_list,
    )
    assert wrote
    return seen[0]


@pytest.mark.parametrize(("kind", "mode"), _MIRRORED)
async def test_a_connected_page_store_source_is_read_by_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, kind: str, mode: str
) -> None:
    src = _mirrored(kind, mode)
    turn_list = AccessList(emails=("named@example.com",), groups=("team@example.com",))
    written = await _written(monkeypatch, src, turn_list)
    # The writer and the rule ask one predicate: where it holds the stored list names the
    # owner alone, and elsewhere the turn's list is stored as read.
    assert domain.owner_only(src) is ((kind, mode) == ("notion", "connected"))
    assert written == (AccessList(owner="owner") if domain.owner_only(src) else turn_list)
    rule = access_rule(src, auth_on=True, mirrors_on=True)
    assert (rule.reader_policy == domain.POLICY_OWNER_ONLY) is domain.owner_only(src)
    if domain.owner_only(src):
        assert rule == AccessRule(domain.POLICY_OWNER_ONLY, stores_copy=True)


@pytest.mark.parametrize(
    "src",
    [
        # A worker row no worker was assigned to, by each of its markers.
        _source("mcp"),
        _source("gdrive", "worker"),
        _source("gdrive", worker_history=domain.WorkerSourceHistory("mcp", "", "{}", "[]", "{}")),
        # An `access` or a mode this build does not write.
        _source("gdrive", access="a-later-build"),
        _source("notion", "shared", domain.MIRRORED_ACCESS),
        _source("recording", "connected", domain.MIRRORED_ACCESS),
        _source("notion", "crawl", domain.MIRRORED_ACCESS),
        _source("gdrive", "connected"),
        _source("gdrive", "a-later-mode", domain.MIRRORED_ACCESS),
    ],
)
def test_a_worker_row_and_an_unserved_access_state_no_rule(src: KnowledgeSource) -> None:
    for auth_on, mirrors_on in _SWITCHES:
        # Never `collection_wide` (everyone) nor `unavailable` (nobody): another build or
        # a worker may serve the row.
        assert access_rule(src, auth_on=auth_on, mirrors_on=mirrors_on) == AccessRule(
            domain.POLICY_NOT_STATED
        )


def test_a_kind_the_sync_gains_states_no_rule_until_a_row_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(domain, "mirror_synced", lambda _src: True)
    src = _source("recording", "connected", domain.MIRRORED_ACCESS)
    assert access_rule(src, auth_on=True, mirrors_on=True) == AccessRule(domain.POLICY_NOT_STATED)


@pytest.mark.parametrize(("kind", "mode"), _MIRRORED)
async def test_a_mirrored_source_is_unavailable_with_sign_in_off(
    monkeypatch: pytest.MonkeyPatch, kind: str, mode: str
) -> None:
    for mirrors_on in (True, False):
        rule = access_rule(_mirrored(kind, mode), auth_on=False, mirrors_on=mirrors_on)
        assert rule == AccessRule(
            domain.POLICY_UNAVAILABLE, domain.REASON_AUTH_OFF, stores_copy=True
        )

    async def unread(*_a: Any, **_k: Any) -> list[Any]:
        raise AssertionError("sign-in off reads no registration")

    # The gate's plan with sign-in off holds no source, so it admits nothing.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(source_access.store, "active_sources", unread)
    with acting_as(principal("viewer", namespaces=("docs",), service_account=False)):
        plan = await source_access.prepare("acme", ["docs"])
    assert plan.sources == {} and not plan.marked
    assert await plan.check([{"namespace": _MIRROR, "source_uri": "https://x/1"}]) == []


def test_mirrored_sources_off_stops_a_connected_or_crawl_rule_and_not_a_shared_mirrored_one() -> (
    None
):
    for kind, mode in _MIRRORED:
        rule = access_rule(_mirrored(kind, mode), auth_on=True, mirrors_on=False)
        if mode == "shared":
            # The switch gates the connected and crawl authorities, not a shared mirror.
            assert rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED
        else:
            assert rule == AccessRule(
                domain.POLICY_UNAVAILABLE, domain.REASON_MIRRORED_SOURCES_OFF, stores_copy=True
            )


@pytest.mark.parametrize(
    ("kind", "items", "later"),
    [
        ("gdrive", [{"type": "file", "id": "f1"}], False),
        ("gdrive", [{"type": "file", "id": "f1"}, {"type": "file", "id": "f2"}], False),
        ("gdrive", [{"type": "file", "id": "f1"}, {"type": "folder", "id": "d1"}], True),
        ("gdrive", [{"type": "shared_drive", "id": "d1"}], True),
        ("gdrive", [{"type": "filter", "name_contains": "plan"}], True),
        ("gdrive", [], True),
        ("notion", [{"type": "page", "id": "p1"}], True),
        ("notion", [{"type": "database", "id": "p1"}], True),
        ("linear", [{"type": "project", "id": "p1"}], True),
        # A file-shaped item of another kind lists a set all the same.
        ("notion", [{"type": "file", "id": "f1"}], True),
        ("recording", [], True),
    ],
)
def test_later_matches_is_false_only_when_every_item_names_one_file(
    kind: str, items: list[dict[str, Any]], later: bool
) -> None:
    assert domain.takes_later_matches(kind, items) is later


@dataclasses.dataclass(frozen=True)
class _Reader:
    """A reader of the place and how the provider admits them to the file: as the
    `owner`, by a share to their `email`, by a share to a `group` (one the crawl selects
    or not), by a `link` anyone may open, or not at all ("")."""

    name: str
    by: str
    subject: str = "reader"
    emails: frozenset[str] = frozenset()
    # The groups Loom holds a current members row naming the reader for.
    selected_groups: frozenset[str] = frozenset()


_OWNER = "owner@example.com"
_READERS = [
    _Reader("the owner", "owner", subject="owner", emails=frozenset({_OWNER})),
    _Reader("a named reader", "email", emails=frozenset({"named@example.com"})),
    _Reader("an unnamed reader", "", emails=frozenset({"unnamed@example.com"})),
    _Reader("a group-only reader", "group", emails=frozenset({"member@example.com"})),
    _Reader(
        "a reader of a selected group",
        "group",
        emails=frozenset({"member@example.com"}),
        selected_groups=frozenset({"team@example.com"}),
    ),
    _Reader("a link-only share", "link", emails=frozenset({"linked@example.com"})),
    # A service account's or an agent's token: no person, so no email proves anything.
    _Reader("a token that reads as nobody", "", subject=""),
    # The provider shares with named@example.com; this reader has not verified it.
    _Reader("a reader whose verified email is not on the list", ""),
]
# The provider's share list of one file: its owner, a person, a group and a link.
_PERMISSIONS = [
    {"type": "user", "role": "owner", "emailAddress": _OWNER},
    {"type": "user", "role": "reader", "emailAddress": "named@example.com"},
    {"type": "group", "role": "reader", "emailAddress": "team@example.com"},
    {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
]


def _named(rule: AccessRule, reader: _Reader, *, listed: bool) -> bool:
    """Whether `rule` names `reader` among those who read the copy. `listed`: the store
    gave the file's share list."""
    if rule.reader_policy == domain.POLICY_COLLECTION_WIDE:
        return True
    if rule.reader_policy == domain.POLICY_OWNER_ONLY:
        return reader.by == "owner"
    if rule.reader_policy != domain.POLICY_SOURCE_PERMISSION_CHECKED or not reader.subject:
        return False
    if reader.by == "group":
        if domain.LIMIT_GROUPS_NOT_EXPANDED in rule.limits:
            return False
        selected_only = domain.LIMIT_SELECTED_GROUPS_ONLY in rule.limits
        return listed and (bool(reader.selected_groups) or not selected_only)
    if reader.by == "link":
        return listed and domain.LIMIT_LINK_SHARES_NOT_READ not in rule.limits
    return reader.by == "owner" or (reader.by == "email" and listed)


async def _turn_list(src: KnowledgeSource, *, listed: bool) -> AccessList:
    """The list `src`'s turn reads for the file, as its sync builds it."""
    permissions = _PERMISSIONS if listed else None
    if src.kind == "linear":
        # `source_sync_linear.turn`: the owner and the project's members.
        return AccessList(owner=src.owner_subject, emails=(_OWNER, "named@example.com"))
    if src.kind == "notion":
        return access_list.UNREAD  # its turn reads no share list
    if src.credential_mode == "crawl":
        person = source_crawl.Person("customer", "person-1", _OWNER, ())
        owners = [{"me": True, "emailAddress": _OWNER}]
        return source_crawl.crawl_access(person, {"permissions": permissions, "owners": owners})
    return await source_sync_mirror._source_access(
        src, "token", {"id": "file-1", "permissions": permissions}, source_sync.TurnResult()
    )


def _evidence(src: KnowledgeSource, stored: AccessList, reader: _Reader) -> Any:
    groups = reader.selected_groups if src.credential_mode == "crawl" else frozenset()
    return source_access.AccessEvidence(
        _MIRROR,
        _SOURCE_ID,
        stored,
        canonical_owner=stored.owner,
        groups=tuple((group, datetime.now(UTC)) for group in groups),
        reader_emails=reader.emails,
    )


# Each mirrored kind and mode with a file whose share list the store gave, and, for the
# folder store, one it gave no list for.
_FILES = [(*source, True) for source in _MIRRORED] + [
    (kind, mode, False) for kind, mode in _MIRRORED if kind == "gdrive"
]


@pytest.mark.parametrize(("kind", "mode", "listed"), _FILES)
async def test_no_rule_names_a_reader_the_permission_check_refuses(
    monkeypatch: pytest.MonkeyPatch, kind: str, mode: str, listed: bool
) -> None:
    src = _mirrored(kind, mode)
    rule = access_rule(src, auth_on=True, mirrors_on=True)
    stored = await _written(monkeypatch, src, await _turn_list(src, listed=listed))
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    for reader in _READERS:
        if reader.by == "owner" and mode == "shared" and not listed:
            # No list and no account of the owner's: nothing proves who owns the file.
            reader = dataclasses.replace(reader, by="")
        if kind != "gdrive" and reader.by in ("group", "link"):
            # A tracker project and a page have members, no group or link share.
            reader = dataclasses.replace(reader, by="")
        evidence = _evidence(src, stored, reader)
        allowed = access_list.allows(
            stored,
            subject=reader.subject,
            canonical_owner=evidence.canonical_owner,
            emails=reader.emails,
            groups=frozenset(group for group, _ in evidence.groups),
        )
        # The rule names exactly the readers the check admits: a policy that promised
        # more, or a limit left out, names one it refuses.
        assert _named(rule, reader, listed=listed) is allowed, reader.name
        plan = source_access.ReadPlan("acme")
        plan.reader = ReaderIdentity(reader.subject, reader.emails, frozenset())
        plan.listing_starts = {(_MIRROR, _SOURCE_ID): datetime.now(UTC)}
        assert plan.current_evidence(evidence) is allowed, reader.name
        # Without a current complete listing the check admits nobody, the owner included.
        plan.listing_starts = {}
        assert plan.current_evidence(evidence) is False, reader.name


def test_the_dashboard_words_every_code_a_rule_carries() -> None:
    # A code the dashboard has no sentence for reads there as one it does not know, and
    # such a policy offers no Add: a code added to the rule needs its sentence with it.
    lib = (Path(__file__).resolve().parents[2] / "frontend/src/lib/knowledgeSources.ts").read_text()
    table = lib[
        lib.index("const POLICY_WORDS") : lib.index("\n}\n", lib.index("function accessRuleWords"))
    ]
    worded = set(re.findall(r'"([a-z_]+)"', table))
    codes = {
        value
        for name, value in vars(domain).items()
        if name.startswith(("POLICY_", "REASON_", "LIMIT_"))
    }
    # The prefixes still collect one code of each kind.
    assert {
        domain.POLICY_OWNER_ONLY,
        domain.REASON_AUTH_OFF,
        domain.LIMIT_LINK_SHARES_NOT_READ,
    } <= codes
    assert codes - worded == set()
