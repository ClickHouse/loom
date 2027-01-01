"""The directories a person preview reads with each source's own credential
(docs/architecture/speaker-erasure.md): a chat workspace's member names, the names the
member ids a preview matched show now; and the user directories of the code-host, tracker
and wiki sources, the accounts each holds under the person's emails.

The workspaces are those `speaker_documents.resolve_slack_org` answered. A directory that
cannot be read (a refused or failed call, the deadline) answers unread with what a
member names pass found before, so a failure never reads as "no name" or "no account".
Every call draws on the budget of the workspace's or source's drawer and ends by the
deadline.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from server.clients import github_issues, linear, notion, slack
from server.knowledge.app import source_draw, source_sync_github
from server.knowledge.app.sources import credential_of
from server.knowledge.app.speaker_documents import SlackSpace
from server.knowledge.domain.kinds.github import USER_ID_PREFIX
from server.knowledge.domain.kinds.github_boards import owners
from server.knowledge.domain.sources import KnowledgeSource

log = logging.getLogger(__name__)

# not a setting: the pages of a wiki's user list one lookup reads (5,000 users); past them
# the list is unread
WIKI_USER_PAGES = 50


@dataclass(frozen=True, slots=True)
class MemberNames:
    names: Mapping[str, str] = field(default_factory=dict)  # member id -> its name now
    readable: bool = True


async def member_names(space: SlackSpace, ids: Sequence[str], *, deadline: float) -> MemberNames:
    """Each of `ids` the workspace holds, with its name as the sync renders a mention of
    it (`users.info`), asked with the workspace's token on its drawer's budget. An id the
    workspace does not hold has no name there; a failed call, or one not answered by the
    deadline (a `time.monotonic()`), ends the pass unread."""
    names: dict[str, str] = {}
    with source_draw.live_scope(space.drawer, deadline=deadline):
        for ident in ids:
            left = deadline - time.monotonic()
            if left <= 0:
                return MemberNames(names, readable=False)
            try:
                async with asyncio.timeout(left):
                    user = await slack.user_info(space.token, ident)
            except (ValueError, slack.NotFound):
                continue  # not a member id of this workspace: no name
            except Exception as e:  # noqa: BLE001 — an unanswered lookup is a line, never a failed preview
                log.info("person directory: users.info failed: %s", type(e).__name__)
                return MemberNames(names, readable=False)
            names[ident] = user.name
    return MemberNames(names)


@dataclass(frozen=True, slots=True)
class Account:
    """An account a source's user directory holds under one of the person's emails."""

    kind: str
    # As a request gives it after `<kind>:`: GitHub's `id:<n>`, a tracker's or wiki's id
    id: str
    name: str  # as the source shows it now: a GitHub login, a tracker's or wiki's name


@dataclass(frozen=True, slots=True)
class Directory:
    """What the user directories of a preview's sources answered."""

    # (namespace, source name) -> the accounts its directory holds under the emails
    found: Mapping[tuple[str, str], tuple[Account, ...]] = field(default_factory=dict)
    # (namespace, source name) of the sources whose directory was not read in full: an
    # account of the person's there may not be found
    unread: frozenset[tuple[str, str]] = frozenset()


class _NotReadInFull(Exception):
    """A directory that answered without what a lookup by email needs."""


async def _code_host(
    credential: str, sources: Sequence[KnowledgeSource], emails: Sequence[str]
) -> list[Account]:
    """The accounts the SAML single sign-on of each owner of the sources' repositories
    ties to `emails`, read with the installation's token: its members' identities, which
    need the App's read access to members."""
    inst = await github_issues.installation(source_sync_github.application(credential))
    found: dict[int, str] = {}
    for owner in sorted({o for s in sources for o in owners(s.items)}):
        for user_id, login in await github_issues.sso_members(inst, owner, emails):
            found.setdefault(user_id, login)
    return [Account("github", f"{USER_ID_PREFIX}{i}", login) for i, login in sorted(found.items())]


async def _tracker(
    credential: str, sources: Sequence[KnowledgeSource], emails: Sequence[str]
) -> list[Account]:
    """The tracker's accounts, disabled ones too, under `emails`, in one request."""
    return [
        Account("linear", i, name) for i, name in await linear.users_by_email(credential, emails)
    ]


async def _wiki(
    credential: str, sources: Sequence[KnowledgeSource], emails: Sequence[str]
) -> list[Account]:
    """The wiki's people under `emails`, its user list read a page at a time until each
    email is found or the list ends. A person listed without an email (an integration that
    may not read users' emails), a page the store says is incomplete and a list past
    WIKI_USER_PAGES pages leave it unread."""
    wanted = set(emails)
    found: dict[str, Account] = {}
    cursor = ""
    for _ in range(WIKI_USER_PAGES):
        page = await notion.users(credential, cursor=cursor)
        if page.incomplete:
            raise _NotReadInFull("wiki users: incomplete page")
        for user in page.results:
            if user.get("type") != "person":
                continue
            person = user.get("person")
            email = person.get("email") if isinstance(person, dict) else None
            if not isinstance(email, str) or not email.strip():
                raise _NotReadInFull("wiki users: no emails")
            ident = str(user.get("id") or "")
            if email.strip().lower() in wanted and notion.valid_id(ident):
                found[email.strip().lower()] = Account("notion", ident, str(user.get("name") or ""))
        cursor = page.next_cursor
        if not cursor or wanted <= found.keys():
            return list(found.values())
    raise _NotReadInFull("wiki users: past the pages read")


_Reader = Callable[[str, Sequence[KnowledgeSource], Sequence[str]], Awaitable[list[Account]]]
# Each kind whose items key their authors by a user id (`discussion.USER_ID_KINDS`) -> how
# its directory is read
_READERS: Mapping[str, _Reader] = {"github": _code_host, "linear": _tracker, "notion": _wiki}


async def _accounts(
    kind: str,
    credential: str,
    sources: Sequence[KnowledgeSource],
    emails: Sequence[str],
    *,
    deadline: float,
) -> tuple[Account, ...] | None:
    """The accounts the directory `sources` share holds under `emails`, drawn on the budget
    of the one with the lowest id its admin did not pause first; None when the read was
    refused, failed or not answered by `deadline`."""
    drawer = min(sources, key=lambda s: (s.paused, s.source_id))
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        with source_draw.live_scope(drawer, deadline=deadline):
            async with asyncio.timeout(left):
                return tuple(await _READERS[kind](credential, sources, emails))
    except Exception as e:  # noqa: BLE001 — an unread directory is a line, never a failed preview
        log.info("person directory: %s lookup failed: %s", kind, type(e).__name__)
        return None


async def lookup(
    sources: Iterable[KnowledgeSource], emails: Iterable[str], *, deadline: float
) -> Directory:
    """The accounts each of `sources` whose kind keys its items' authors by a user id holds
    under `emails`, read with the source's own credential: once per kind and credential
    the sources share, side by side, every read by `deadline` (a `time.monotonic()`). A
    paused source is still read, since an erasure must not lose a person's accounts to a
    pause. A source whose credential does not open is unread, a connected one too: its
    directory is never read with its owner's account."""
    wanted = sorted({e.strip().lower() for e in emails if e.strip()})
    if not wanted:
        return Directory()
    shared: dict[tuple[str, str], list[KnowledgeSource]] = {}
    unread: set[tuple[str, str]] = set()
    for src in sources:
        if src.kind not in _READERS:
            continue
        if credential := credential_of(src, warn=False):
            shared.setdefault((src.kind, credential), []).append(src)
        else:
            unread.add((src.namespace, src.name))
    answers = await asyncio.gather(
        *(_accounts(k, c, held, wanted, deadline=deadline) for (k, c), held in shared.items())
    )
    found: dict[tuple[str, str], tuple[Account, ...]] = {}
    for held, answer in zip(shared.values(), answers, strict=True):
        for src in held:
            if answer is None:
                unread.add((src.namespace, src.name))
            elif answer:
                found[src.namespace, src.name] = answer
    return Directory(found, frozenset(unread))


__all__ = ["WIKI_USER_PAGES", "Account", "Directory", "MemberNames", "lookup", "member_names"]
