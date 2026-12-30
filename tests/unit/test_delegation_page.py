# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The authorization page a bot's consent link opens (`server.auth.delegation_page`): it
shows the signed-in person the bot's roles on what they read themself, records what it
showed and the bot still holds on Approve and nothing on Deny, answers a link once, and
refuses another person, a stale link and a ticket of another kind."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from server.auth import (
    authz,
    claims,
    consent,
    fail_closed,
    login,
    machines,
    oauth,
    oidc,
    scim,
    tenancy,
)
from server.auth.jwt import AuthInfo
from server.auth.oauth_store import token_id
from server.core import instances, request_work
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    GrantBusyError,
    OrgNotFoundError,
    OrgSuspendedError,
    WrongCellError,
)
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app
from tests.unit.test_consent import (  # noqa: F401 — the fixtures
    CHALLENGE,
    RETURN,
    Store,
    _bot,
    _link,
    directory,
    revoked,
    store,
)

pytestmark = pytest.mark.usefixtures("revoked", "auth_attempts")

BASE = "https://loom.example.com"
PEOPLE = {"ada": ("ada", "acme", ["ada"], ["writer"]), "bob": ("bob", "acme", ["bob"], ["writer"])}


@pytest.fixture
def site(
    monkeypatch: pytest.MonkeyPatch, store: Store, directory: dict[str, Any]
) -> dict[str, Any]:
    """A password deployment with delegation on, one consented bot whose ceiling holds
    `support`, `faq` and `secret`, on which ada holds no grant of her own (`own`)."""
    from server.auth import login

    seen: dict[str, Any] = {"own": {"support": "writer", "faq": "admin"}, "unreadable": False}
    seen["outcomes"] = []
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(oauth, "host_connection", AsyncMock(return_value=None))
    monkeypatch.setattr(instances, "fleet_at_cached", AsyncMock(return_value=True))
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))

    async def live_roles(m: Any) -> list[tuple[str, str]]:
        return list(m["ns_roles"])

    async def admits(
        self: authz.CachedGate, auth: AuthInfo, ns: str, role: Role, **_: bool
    ) -> bool:
        """An org admin's reach admits every namespace; anyone else, their own grants."""
        if seen["unreadable"]:
            fail_closed.note_unreadable()
            return False
        if auth.has_role(Role.ORG_ADMIN):
            return True
        held = seen["own"].get(ns)
        return held is not None and Role[held.upper()] >= role

    async def credentials(identifier: str, password: str, **_: Any) -> Any:
        return PEOPLE.get(identifier) if password == "pw" else None

    monkeypatch.setattr(machines, "live_roles", live_roles)
    monkeypatch.setattr(authz.CachedGate, "_verdict", admits)
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock())
    monkeypatch.setattr(login, "resolve_user_credentials", credentials)
    monkeypatch.setattr(login, "sso_only_refusal", AsyncMock(return_value=""))
    monkeypatch.setattr(scim, "refuses_subject", AsyncMock(return_value=False))
    monkeypatch.setattr(
        metrics, "record_delegation", lambda *, outcome: seen["outcomes"].append(outcome)
    )
    return seen


def _client() -> TestClient:
    return TestClient(oauth_app(), base_url=BASE, follow_redirects=False)


def _sign_in(client: TestClient, state: str, who: str = "ada") -> Any:
    form = {"state": state, "identifier": who, "password": "pw"}
    return client.post(consent.PAGE_PATH, data=form, headers={"x-request-id": "req-1"})


def _ticket(page: Any) -> str:
    found = re.search(r'name="ticket" value="([^"]+)"', page.text)
    assert found is not None, page.text
    return found.group(1)


def _decide(client: TestClient, ticket: str, decision: str) -> Any:
    return client.post(
        f"{consent.PAGE_PATH}/decide",
        data={"ticket": ticket, "decision": decision},
        headers={"x-request-id": "req-2"},
    )


def test_the_link_opens_the_sign_in_form_where_there_is_no_identity_provider(
    site: dict[str, Any],
) -> None:
    r = _client().get(consent.PAGE_PATH, params={"state": _link()})
    assert r.status_code == 200
    assert f'action="{consent.PAGE_PATH}"' in r.text and 'name="password"' in r.text
    assert "helpdesk" in r.text


def test_the_password_form_signs_in_to_the_org_the_signed_link_names(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the post reads the org to sign in to from a form field the browser can
    change, when the signed link already names it."""
    from server.auth import login

    asked: list[str] = []

    async def credentials(identifier: str, password: str, *, org: str, **_: Any) -> Any:
        asked.append(org)
        return PEOPLE[identifier]

    monkeypatch.setattr(login, "resolve_user_credentials", credentials)
    state = _link()
    assert 'name="org"' not in _client().get(consent.PAGE_PATH, params={"state": state}).text
    form = {"state": state, "org": "other", "identifier": "ada", "password": "pw"}
    assert _client().post(consent.PAGE_PATH, data=form).status_code == 200
    assert asked == ["acme"]


def test_with_an_identity_provider_the_link_starts_a_delegation_sign_in_in_its_org(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    started = AsyncMock(return_value=oauth.html_page("idp", "to the idp"))
    monkeypatch.setattr(oauth, "start_oidc_login", started)
    state = _link()
    assert _client().get(consent.PAGE_PATH, params={"state": state}).status_code == 200
    (kind, _address), data = started.await_args.args, started.await_args.kwargs
    assert kind == "delegation" and data["link"] == state and data["org"] == "acme"
    assert not oauth.refreshes("delegation", {})
    assert oauth.restart_url({"kind": "delegation", "link": state}).startswith(
        f"{consent.PAGE_PATH}?state="
    )


def test_the_page_names_the_bot_what_it_reads_whom_for_and_the_expiry(
    site: dict[str, Any], store: Store
) -> None:
    page = _sign_in(_client(), _link())
    assert page.status_code == 200
    text = page.text
    assert "Signed in as <b>ada</b>" in text and "helpdesk" in text
    assert "<td>support</td><td>writer</td>" in text and "<td>faq</td><td>viewer</td>" in text
    # It lists a writer role, so it asks to act, not to read.
    assert "Let <b>helpdesk</b> act as you?" in text and "asks to act as you" in text
    assert "Until: " in text and "Audiences" not in text and "nor more than" not in text
    # A link that names no audience binds nothing: the one line says what the bot reads.
    assert "Reads what you can read, within the bot's own access" in text
    assert "It reads for you only what you can read yourself." not in text
    assert "helpdesk.example.com" in text
    assert store.rows == []


def test_a_page_that_lists_viewer_roles_alone_asks_to_read(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot(read_only=True)))
    text = _sign_in(_client(), _link()).text
    assert "<td>support</td><td>viewer</td>" in text
    assert "Let <b>helpdesk</b> read as you?" in text and "asks to read as you" in text


@pytest.mark.parametrize("how", ["outright", "cutoff"])
def test_a_revoked_person_signing_in_with_a_password_is_refused(
    how: str, site: dict[str, Any], store: Store, revoked: dict[str, Any]
) -> None:
    """Fails when the password form signs in a person revoked outright, or one a cutoff
    covers, and the page records their approval: the page mints no token, so no token
    check refuses them."""
    if how == "outright":
        revoked["outright"].add("ada")
    else:
        revoked["cutoffs"]["ada"] = int(time.time()) + 60
    page = _sign_in(_client(), _link())
    assert page.status_code == 403 and "Your sign-in is revoked" in page.text
    assert 'name="ticket"' not in page.text and "support" not in page.text
    assert store.rows == []


async def test_a_revoked_person_signing_in_at_the_identity_provider_is_refused(
    site: dict[str, Any], store: Store, revoked: dict[str, Any]
) -> None:
    revoked["outright"].add("ada")
    pending = {"kind": "delegation", "link": _link(), "org": "acme"}
    identity = ("ada", "acme", ["ada"], ["writer"])
    page = await oauth._signed_in_as(pending, identity, "", "ada@example.com")
    body = page.body.decode()
    assert page.status_code == 403 and "Your sign-in is revoked" in body
    assert 'name="ticket"' not in body and store.rows == []


@pytest.mark.parametrize("now", [None, 4, 3], ids=["disabled", "version-changed", "unchanged"])
def test_an_approval_through_an_org_connection_that_changed_records_nothing(
    now: int | None, site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Approve records a consent through an org connection disabled or changed
    since the sign-in started at it, as a connect approval never mints through one."""
    import asyncio
    from types import SimpleNamespace

    from server.auth import delegation_page, org_connections

    via = org_connections.Via("acme", "conn-1", "https://idp.acme.example", 3)
    pending = {"kind": "delegation", "link": _link(), **via.pending_fields()}
    page = asyncio.run(delegation_page.consent_page(pending, PEOPLE["ada"], "ada@example.com"))
    ticket = re.search(r'name="ticket" value="([^"]+)"', page.body.decode())
    assert ticket is not None
    serving = None if now is None else SimpleNamespace(connection_id="conn-1", version=now)
    monkeypatch.setattr(org_connections, "serving", AsyncMock(return_value=serving))
    client = _client()
    r = _decide(client, ticket.group(1), "approve")
    if now == 3:
        assert r.status_code == 303 and len(store.rows) == 1
        return
    assert r.status_code == 400 and "This approval has expired" in r.text
    assert store.rows == []
    # The ticket is taken: the same approval sent again answers the same.
    assert _decide(client, ticket.group(1), "approve").status_code == 400


def test_an_approval_whose_code_is_not_signed_says_it_was_recorded(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the page answers "Not recorded" for a consent it recorded: the person
    would approve again and believe the first approval never took."""
    client = _client()
    ticket = _ticket(_sign_in(client, _link()))
    monkeypatch.setattr(consent, "_code", Mock(side_effect=RuntimeError("keyring went stale")))
    r = _decide(client, ticket, "approve")
    assert r.status_code == 503 and "Approved, but the bot was not told" in r.text
    assert "Not recorded" not in r.text and "req-2" in r.text and len(store.rows) == 1


def test_a_cutoff_after_the_page_was_shown_refuses_its_approval(
    site: dict[str, Any], store: Store, revoked: dict[str, Any]
) -> None:
    """Fails when Approve checks only the sign-in's moment on the page: a cutoff written
    while the page was open would leave the approval standing."""
    client = _client()
    ticket = _ticket(_sign_in(client, _link()))
    revoked["cutoffs"]["ada"] = int(time.time()) + 60
    r = _decide(client, ticket, "approve")
    assert r.status_code == 403 and "Your sign-in is revoked" in r.text
    assert store.rows == []


@pytest.mark.parametrize("role", ["writer", "org_admin"])
async def test_a_namespace_the_person_cannot_read_is_never_shown_nor_recorded(
    role: str, site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the page shows or the consent records `secret`, which the bot reaches and
    ada reads through no grant of her own, as an org admin's view of the org would."""
    monkeypatch.setitem(PEOPLE, "ada", ("ada", "acme", ["ada"], [role]))
    client = _client()
    page = _sign_in(client, _link())
    assert "secret" not in page.text
    ticket = _ticket(page)
    held = await oauth.store.pending(token_id(ticket))
    assert held is not None and held["roles"] == [["support", "writer"], ["faq", "viewer"]]
    r = _decide(client, ticket, "approve")
    assert r.status_code == 303
    (row,) = store.rows
    assert row["ns_roles"] == [("support", "writer"), ("faq", "viewer")]


def test_a_ceiling_the_person_reads_none_of_has_nothing_to_approve(
    site: dict[str, Any], store: Store
) -> None:
    site["own"] = {"other": "admin"}
    page = _sign_in(_client(), _link())
    assert "nothing to approve" in page.text and 'name="ticket"' not in page.text
    assert store.rows == []


async def test_approve_records_only_what_the_bot_still_holds(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Approve records a namespace a replace took from the bot after the page
    showed it."""
    client = _client()
    ticket = _ticket(_sign_in(client, _link()))
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot(ns_roles=[("faq", "viewer")])))
    assert _decide(client, ticket, "approve").status_code == 303
    (row,) = store.rows
    assert row["ns_roles"] == [("faq", "viewer")]
    # None of them left: nothing to approve, nothing recorded, and the link unspent.
    ticket = _ticket(_sign_in(client, state := _link()))
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot(ns_roles=[("x", "viewer")])))
    r = _decide(client, ticket, "approve")
    assert r.status_code == 200 and "nothing to approve" in r.text
    assert len(store.rows) == 1
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    assert _decide(client, _ticket(_sign_in(client, state)), "approve").status_code == 303


def test_deny_records_nothing_and_sends_access_denied_with_the_bots_state(
    site: dict[str, Any], store: Store
) -> None:
    client = _client()
    r = _decide(client, _ticket(_sign_in(client, _link())), "deny")
    assert r.status_code == 303
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query == {"error": ["access_denied"], "state": ["s-1"]}
    assert store.rows == [] and site["outcomes"] == ["denied"]


def _bound_link(*audiences: str) -> str:
    state, _ = consent.link(
        "acme",
        "helpdesk",
        hint="ada@example.com",
        return_url=RETURN,
        client_state="s-1",
        code_challenge=CHALLENGE,
        now=datetime.now(UTC),
        audiences=audiences,
    )
    return state


@pytest.fixture
def groups(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The display names of the org's live groups, by id, as the page reads them."""
    from server.auth import sharing

    names = {"eng": "Engineering"}

    async def group_names(org: str, group_ids: list[str]) -> dict[str, str]:
        assert org == "acme"
        return {g: names[g] for g in group_ids if g in names}

    monkeypatch.setattr(sharing, "group_names", group_names)
    return names


def test_a_link_bound_to_a_group_names_it_by_its_display_name_and_both_bounds(
    site: dict[str, Any], groups: dict[str, str]
) -> None:
    text = _sign_in(_client(), _bound_link("group:eng")).text
    assert "Reads for you only what group Engineering may also read" in text
    assert "It reads for you only what you can read yourself." in text
    assert "group:eng" not in text and "within the bot's own access" not in text


def test_several_audiences_are_named_in_words_and_a_deleted_group_by_none_of_its_names(
    site: dict[str, Any], groups: dict[str, str]
) -> None:
    text = _sign_in(_client(), _bound_link("everyone", "group:gone", "public")).text
    assert (
        "Reads for you only what everyone in the org, a group no longer in the org or anyone "
        "outside the org may also read"
    ) in text
    assert "gone" not in text.replace("no longer", "")


def test_groups_that_cannot_be_read_show_the_unrecorded_page_and_save_no_ticket(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import sharing

    monkeypatch.setattr(sharing, "group_names", AsyncMock(side_effect=RuntimeError("CH away")))
    page = _sign_in(_client(), _bound_link("group:eng"))
    assert page.status_code == 503 and "req-1" in page.text and 'name="ticket"' not in page.text


def test_approve_records_the_audiences_the_signed_link_names(
    site: dict[str, Any], store: Store, groups: dict[str, str]
) -> None:
    client = _client()
    ticket = _ticket(_sign_in(client, _bound_link("everyone", "group:eng")))
    assert _decide(client, ticket, "approve").status_code == 303
    (row,) = store.rows
    assert row["audiences"] == ["everyone", "group:eng"]


def test_a_denied_link_is_refused_an_approval(site: dict[str, Any], store: Store) -> None:
    """Fails when Deny leaves the link's nonce unspent: the bot, told `access_denied` for
    its state, would then get a code for the same state from another page of the link."""
    client, state = _client(), _link()
    denying, approving = _ticket(_sign_in(client, state)), _ticket(_sign_in(client, state))
    assert _decide(client, denying, "deny").status_code == 303
    again = _decide(client, approving, "approve")
    assert again.status_code == 409 and "used already" in again.text
    assert store.rows == [] and site["outcomes"] == ["denied"]


def test_approve_records_one_consent_and_sends_a_code_with_the_bots_state(
    site: dict[str, Any], store: Store
) -> None:
    client = _client()
    ticket = _ticket(_sign_in(client, _link()))
    r = _decide(client, ticket, "approve")
    assert r.status_code == 303
    url = urlsplit(r.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == RETURN
    query = parse_qs(url.query)
    assert set(query) == {"code", "state"} and query["state"] == ["s-1"]
    assert len(store.rows) == 1 and store.rows[0]["person_id"] == "ada"
    assert site["outcomes"] == ["approved"]
    # The ticket is spent: a second post of it finds nothing.
    assert _decide(client, ticket, "approve").status_code == 400


def test_an_approvals_journal_record_names_the_person(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the page's approval records its widening with no actor: the request
    that approves is not the one that signed the person in, and binds no caller of its
    own."""
    from server.core import governance_journal
    from server.memory.app.provenance import writer_actor

    monkeypatch.setattr(governance_journal, "_actor", writer_actor)
    client = _client()
    assert _decide(client, _ticket(_sign_in(client, _link())), "approve").status_code == 303
    (record,) = [change for step, change in store.log if step == "widening"]
    assert record.actor == "human:ada"


def test_a_link_approved_once_is_refused_a_second_time(site: dict[str, Any], store: Store) -> None:
    client, state = _client(), _link()
    first, second = _ticket(_sign_in(client, state)), _ticket(_sign_in(client, state))
    assert _decide(client, first, "approve").status_code == 303
    again = _decide(client, second, "approve")
    assert again.status_code == 409 and "used already" in again.text
    assert len(store.rows) == 1


def test_a_consent_that_cannot_be_written_shows_the_page_that_asks_for_a_new_link(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write that failed after the link was spent is told it recorded nothing:
    one cut off may still land."""
    monkeypatch.setattr(store, "insert", AsyncMock(side_effect=RuntimeError("CH away")))
    client = _client()
    r = _decide(client, _ticket(_sign_in(client, _link())), "approve")
    assert r.status_code == 503 and "Your approval may not be recorded" in r.text
    assert "this link is used up. Ask the bot for a new link and approve again." in r.text
    assert "req-2" in r.text and "try again" not in r.text.lower()
    assert store.rows == []


def test_a_deny_that_fails_says_the_bot_was_not_told(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Deny whose store fails is asked to approve again, which the person
    never meant to do."""
    client = _client()
    ticket = _ticket(_sign_in(client, _link()))
    unavailable = consent.ConsentUnavailable("Loom could not spend the link now")
    monkeypatch.setattr(consent, "deny", AsyncMock(side_effect=unavailable))
    r = _decide(client, ticket, "deny")
    assert r.status_code == 503 and r.headers["content-type"].startswith("text/html")
    assert "Your answer was not sent" in r.text and "denied it" in r.text
    assert "approve again" not in r.text and "req-2" in r.text and store.rows == []


def test_an_approval_whose_consent_another_change_holds_answers_the_page_not_json(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the consent claim another change to the same bot and person holds
    escapes as the JSON of GRANT_BUSY: the link is spent by then, so the person's browser
    is told in a page to ask the bot for a new link."""

    @asynccontextmanager
    async def held(*_: Any) -> AsyncIterator[None]:
        raise GrantBusyError("another change to the consent is running; retry shortly")
        yield

    monkeypatch.setattr(consent, "consent_change", held)
    client = _client()
    r = _decide(client, _ticket(_sign_in(client, _link())), "approve")
    assert r.status_code == 503 and r.headers["content-type"].startswith("text/html")
    assert "Ask the bot for a new link and approve again." in r.text and "req-2" in r.text
    assert store.rows == []


@pytest.mark.parametrize(
    "failing", ["link_read", "scim_check", "page", "unreadable", "ticket_save"]
)
def test_a_store_that_fails_before_the_person_answers_says_to_open_the_link_again(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Fails when a failure before anything was shown to approve escapes as the error's
    JSON, answers "Not recorded" and asks the person to approve again, or gives advice of
    its own: the link's read, the SCIM check at the password form, a read past its
    deadline while the page is built, a grant read of what the person reads themself, and
    the save of the page's ticket. The link is not spent, so it opens again."""
    if failing == "link_read":
        unread = Mock(side_effect=consent.ConsentUnavailable("the keyring is not loaded"))
        monkeypatch.setattr(consent, "read_link", unread)
    elif failing == "scim_check":
        monkeypatch.setattr(scim, "refuses_subject", AsyncMock(side_effect=login.SignInUnavailable))
    elif failing == "page":
        timed_out = AsyncMock(side_effect=BackendTimeoutError("read ran past 30 s"))
        monkeypatch.setattr(machines, "live_roles", timed_out)
    elif failing == "unreadable":
        site["unreadable"] = True
    else:
        busy = AsyncMock(side_effect=claims.Busy("the ticket store is away"))
        monkeypatch.setattr(oauth.store, "save_pending", busy)
    page = _sign_in(_client(), _link())
    assert page.status_code == 503 and page.headers["content-type"].startswith("text/html")
    assert "Not available right now" in page.text and "Open the link again" in page.text
    assert "Not recorded" not in page.text and "approve again" not in page.text
    assert "req-1" in page.text and 'name="ticket"' not in page.text


def test_a_link_whose_return_url_the_bot_dropped_sends_nothing_there(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page opened before a replace dropped the link's redirect URI still
    sends an approval or a denial, with the bot's state, to that URI."""
    client, state = _client(), _link()
    approving, denying = _ticket(_sign_in(client, state)), _ticket(_sign_in(client, state))
    moved = _bot(redirect_uris=["https://helpdesk.example.com/elsewhere"])
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=moved))
    for ticket, decision in ((approving, "approve"), (denying, "deny")):
        r = _decide(client, ticket, decision)
        assert r.status_code == 403 and "location" not in r.headers
        assert "no longer at the address this link returns to" in r.text
    assert _sign_in(client, _link()).status_code == 403
    assert store.rows == [] and site["outcomes"] == []


def test_another_person_gets_the_refusal_page_and_nothing_is_recorded(
    site: dict[str, Any], store: Store
) -> None:
    page = _sign_in(_client(), _link(), who="bob")
    assert page.status_code == 403 and "made for another account" in page.text
    assert "Signed in as <b>bob</b>" in page.text and 'name="ticket"' not in page.text
    assert store.rows == [] and site["outcomes"] == ["hint_mismatch"]


def test_a_person_of_another_org_gets_the_refusal_page(site: dict[str, Any], store: Store) -> None:
    PEOPLE["eve"] = ("ada", "other", ["ada"], ["writer"])
    try:
        page = _sign_in(_client(), _link(), who="eve")
    finally:
        del PEOPLE["eve"]
    assert page.status_code == 403 and store.rows == []


def test_an_account_whose_handle_no_token_carries_is_refused_at_the_password_form(
    site: dict[str, Any], store: Store
) -> None:
    """Fails when the password form signs in an account whose login handle no Loom token
    carries (`login.handle_refusal`), which every other sign-in refuses."""
    PEOPLE["public"] = ("public", "acme", ["public"], ["writer"])
    try:
        page = _sign_in(_client(), _link(), who="public")
    finally:
        del PEOPLE["public"]
    assert page.status_code == 403 and "no Loom token carries" in page.text
    assert 'name="ticket"' not in page.text and store.rows == []


def test_an_expired_link_answers_gone_and_records_nothing(
    site: dict[str, Any], store: Store
) -> None:
    from datetime import UTC, datetime, timedelta

    old = datetime.now(UTC) - timedelta(seconds=settings.auth_delegation_link_ttl_s + 120)
    r = _client().get(consent.PAGE_PATH, params={"state": _link(old)})
    assert r.status_code == 410 and "Ask the bot for a new one" in r.text
    assert _sign_in(_client(), _link(old)).status_code == 410
    assert store.rows == []


def test_with_delegation_off_the_page_says_so(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    r = _client().get(consent.PAGE_PATH, params={"state": _link()})
    assert r.status_code == 403 and "Bots cannot use Loom as people on this server" in r.text


def test_before_every_replica_serves_the_page_it_waits(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instances, "fleet_at_cached", AsyncMock(return_value=False))
    assert _client().get(consent.PAGE_PATH, params={"state": _link()}).status_code == 503


@pytest.mark.parametrize(
    ("refusal", "status", "heading"),
    [
        (WrongCellError("acme", cell="eu-1"), 409, "This link is not served here"),
        (OrgSuspendedError("acme", "suspended"), 403, "This organization is suspended"),
        (OrgNotFoundError("acme"), 404, "This organization is not on this server"),
        (BackendUnavailableError("unread", operation="tenancy"), 503, "Not available right now"),
    ],
)
async def test_a_link_of_an_org_the_cell_check_refuses_signs_in_and_records_nothing(
    site: dict[str, Any],
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    status: int,
    heading: str,
) -> None:
    """Fails when a page, or the identity provider's callback, reads an account or records
    a consent for a link whose org this cell does not hold active (held elsewhere,
    suspended, with no registry row, or unread), when its check could place the org (it
    names no principal), or when the page names the cell that holds the org."""
    client = _client()
    state = _link()
    ticket = _ticket(_sign_in(client, state))  # shown while the org was held
    asked: list[tuple[str, Any]] = []

    async def refused(org: str, auth: Any) -> None:
        asked.append((org, auth))
        raise refusal

    monkeypatch.setattr(tenancy, "ensure_held", refused)
    monkeypatch.setattr(login, "resolve_user_credentials", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(oauth, "_account_for", AsyncMock(side_effect=AssertionError))
    pages = [
        (page.status_code, page.text)
        for page in (
            client.get(consent.PAGE_PATH, params={"state": state}),
            _sign_in(client, state),
            _decide(client, ticket, "approve"),
        )
    ]
    # The identity provider's callback, before the account is read, and a sign-in that
    # resumes after an account link or a first sign-in, once it is. The refused callback
    # revokes the IdP token it holds: the approval keeps none.
    revoked = AsyncMock(return_value=True)
    monkeypatch.setattr(oidc, "revoke", revoked)
    pending = {"kind": "delegation", "link": state, "org": "acme"}
    email = "ada@example.com"
    for page in (
        await oauth.finish_sign_in(pending, email, {"email": email}, "idp-refresh"),
        await oauth._signed_in_as(pending, ("ada", "acme", ["ada"], ["writer"]), "", email),
    ):
        pages.append((page.status_code, page.body.decode()))
    for code, text in pages:
        assert code == status and heading in text and "eu-1" not in text
        assert 'name="password"' not in text and 'name="ticket"' not in text
    assert asked == [("acme", None)] * 5
    assert [c.args for c in revoked.await_args_list] == [("idp-refresh",)]
    assert store.rows == []


async def test_an_identity_provider_sign_in_of_a_link_that_opens_reads_the_account(
    site: dict[str, Any], store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the callback's link check refuses a link that opens in an org this cell
    holds, or keeps the account from being read: the sign-in reads it and ends on the
    authorization page."""
    identity = ("ada", "acme", ["ada"], ["writer"])
    account_for = AsyncMock(return_value=identity)
    monkeypatch.setattr(oauth, "_account_for", account_for)
    monkeypatch.setattr(oauth.sso_links, "attest_domain", AsyncMock())
    pending = {"kind": "delegation", "link": _link(), "org": "acme"}
    email = "ada@example.com"
    page = await oauth.finish_sign_in(pending, email, {"email": email}, "")
    body = page.body.decode()
    assert page.status_code == 200 and f"Signed in as <b>{email}</b>" in body
    assert 'name="ticket"' in body and "<td>support</td><td>writer</td>" in body
    assert account_for.await_count == 1 and store.rows == []


async def test_a_ticket_of_another_kind_is_refused_and_left_as_it_was(
    site: dict[str, Any],
) -> None:
    await oauth.store.save_pending(token_id("connect-ticket"), {"kind": "connect"})
    r = _decide(_client(), "connect-ticket", "approve")
    assert r.status_code == 400
    assert await oauth.store.pending(token_id("connect-ticket")) == {"kind": "connect"}


async def test_an_identity_provider_sign_in_ends_on_the_page_as_the_verified_email(
    site: dict[str, Any],
) -> None:
    pending = {"kind": "delegation", "link": _link(), "org": "acme"}
    identity = ("ada", "acme", ["ada"], ["writer"])
    page = await oauth._signed_in_as(pending, identity, "", "ada@example.com")
    assert page.status_code == 200 and "Signed in as <b>ada@example.com</b>" in page.body.decode()


async def test_a_keyring_that_cannot_be_read_still_says_who_is_signed_in(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import delegation_page

    state = _link()
    unread = Mock(side_effect=consent.ConsentUnavailable("the keyring is not read"))
    monkeypatch.setattr(consent, "read_link", unread)
    pending = {"kind": "delegation", "link": state}
    page = await delegation_page.consent_page(pending, PEOPLE["ada"], "ada@example.com")
    assert page.status_code == 503 and "Signed in as <b>ada@example.com</b>" in page.body.decode()


async def test_the_longest_link_fits_a_sign_in_at_the_identity_provider(
    site: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link `delegation.consent_link` issues seals into a sign-in cookie
    past what a browser keeps, so the person never reaches the page."""
    from server.auth import oidc
    from tests.unit.org_connection_fake import connection

    authorize = AsyncMock(return_value="https://idp.acme.example/authorize")
    monkeypatch.setattr(oidc, "build_authorize_url", authorize)
    started = await oauth.start_oidc_login(
        "delegation",
        "203.0.113.5",
        connection=connection(),
        link="x" * consent.STATE_MAX,
        org="acme",
    )
    assert started.status_code == 302


# -- a renewal link ----------------------------------------------------------------------------


async def _renewal(store: Store, **over: Any) -> tuple[consent.Consent, str]:
    seen = consent.Seen()
    roles = [("support", "viewer"), ("secret", "viewer")]
    audiences = over.get("audiences", ())
    await consent.record(
        "acme", "helpdesk", "ada", roles=roles, days=3, seen=seen, audiences=audiences
    )
    assert seen.consent is not None
    url = consent.renewal_link(
        "acme", "helpdesk", "ada", seen.consent.consent_id, now=over.get("now") or consent._now()
    )
    return seen.consent, parse_qs(urlsplit(url).query)["state"][0]


@pytest.fixture
def issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's own address, which a renewal link opens, and ada's view of the
    org, which hides the restricted `secret`."""
    from server.auth import org_view

    async def view(auth: Any, org: str, **_: Any) -> org_view.OrgWideView | None:
        return org_view.OrgWideView(hidden=frozenset({"secret"}), readable=frozenset())

    monkeypatch.setattr(settings, "oauth_issuer", BASE)
    monkeypatch.setattr(org_view, "org_wide_view", view)


async def test_a_renewal_shows_the_consent_and_approve_extends_it_with_no_code(
    site: dict[str, Any], store: Store, issuer: None
) -> None:
    c, state = await _renewal(store)
    client = _client()
    page = _sign_in(client, state)
    assert page.status_code == 200
    assert "Keep letting <b>helpdesk</b> read as you?" in page.text
    # A namespace the person's view hides is not named.
    assert "<td>support</td><td>viewer</td>" in page.text and "secret" not in page.text
    assert "Reads what you can read, within the bot's own access" in page.text
    assert "Until: " in page.text and "Loom sends your answer" not in page.text
    assert len(store.rows) == 1
    r = _decide(client, _ticket(page), "approve")
    assert r.status_code == 200 and "Renewed until" in r.text
    assert [row["consent_id"] for row in store.rows] == [c.consent_id] * 2
    assert store.rows[-1]["expires_at"] > store.rows[0]["expires_at"]
    assert site["outcomes"] == ["renewed"]


async def test_a_renewal_whose_view_a_failed_read_cut_is_not_shown_now(
    site: dict[str, Any], store: Store, issuer: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a view a failed sharing read cut is shown as whole: the table would leave
    out a collection the person still reads, and an approval would renew more than the
    page named. The page answers as for a view that cannot be told, and records nothing."""
    from contextvars import ContextVar

    from server.auth import fail_closed, org_view

    async def cut(auth: Any, org: str, **_: Any) -> org_view.OrgWideView:
        fail_closed.note_unreadable()  # `sharing.readable` failed: the own collection alone
        return org_view.OrgWideView(hidden=frozenset(), readable=frozenset())

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(org_view, "org_wide_view", cut)
    _, state = await _renewal(store)
    page = _sign_in(_client(), state)
    assert page.status_code == 503 and "Not available right now" in page.text
    assert 'name="ticket"' not in page.text and len(store.rows) == 1


async def test_a_failure_noted_before_the_renewal_view_does_not_cut_it(
    site: dict[str, Any], store: Store, issuer: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failure another check noted earlier in the request is taken as the
    view's own: the page would answer 503 to a view that was read whole."""
    from contextvars import ContextVar

    from server.auth import fail_closed

    renewing = consent.renewing

    async def noted_first(*args: Any, **kwargs: Any) -> consent.Consent:
        fail_closed.note_unreadable()  # another check's read, earlier in the request
        return await renewing(*args, **kwargs)

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(consent, "renewing", noted_first)
    _, state = await _renewal(store)
    page = _sign_in(_client(), state)
    assert page.status_code == 200 and 'name="ticket"' in page.text
    assert "<td>support</td><td>viewer</td>" in page.text


async def test_a_renewal_of_a_bound_consent_names_its_audience_and_keeps_it(
    site: dict[str, Any], store: Store, issuer: None, groups: dict[str, str]
) -> None:
    _, state = await _renewal(store, audiences=["group:eng"])
    client = _client()
    page = _sign_in(client, state)
    assert "Reads for you only what group Engineering may also read" in page.text
    assert _decide(client, _ticket(page), "approve").status_code == 200
    assert [row["audiences"] for row in store.rows] == [["group:eng"]] * 2


async def test_deny_of_a_renewal_changes_nothing(
    site: dict[str, Any], store: Store, issuer: None
) -> None:
    _, state = await _renewal(store)
    client = _client()
    r = _decide(client, _ticket(_sign_in(client, state)), "deny")
    assert r.status_code == 200 and "Nothing changed" in r.text
    assert len(store.rows) == 1 and site["outcomes"] == ["denied"]


async def test_a_renewal_of_a_consent_that_ended_says_so_and_records_nothing(
    site: dict[str, Any], store: Store, issuer: None
) -> None:
    c, state = await _renewal(store)
    key = consent.ConsentKey(c.bot, c.person, c.consent_id)
    await consent.revoke("acme", key, by="ada", reason="test")
    page = _sign_in(_client(), state)
    assert page.status_code == 410 and "This consent has ended" in page.text
    assert 'name="ticket"' not in page.text and len(store.rows) == 2


async def test_an_expired_renewal_link_asks_the_bot_again_and_another_person_is_refused(
    site: dict[str, Any], store: Store, issuer: None
) -> None:
    from datetime import timedelta

    old = consent._now() - timedelta(seconds=settings.auth_delegation_link_ttl_s + 120)
    _, stale = await _renewal(store, now=old)
    gone = _client().get(consent.PAGE_PATH, params={"state": stale})
    assert gone.status_code == 410 and "This renewal link has expired" in gone.text
    _, state = await _renewal(store)
    refused = _sign_in(_client(), state, who="bob")
    assert 'name="ticket"' not in refused.text
    assert site["outcomes"] == ["hint_mismatch"]
