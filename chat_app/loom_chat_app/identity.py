"""Who the app asks Loom for, decided before any Loom call.

Loom acts for a person named by their email, so the app maps a person to a Loom subject
only when the platform confirmed the email belongs to them and its domain is one the
config names. A bot is asked for only when the config lists it as an automation, and
then as the app itself. A person the app cannot map is refused, or, under
`identity.unmapped: service`, asked for as the app itself with the person named. Before
the assistant is asked for a mapped person, `confirm_grant` has Loom confirm that it
may act for them and, under `identity.required_grant`, that they hold a grant of their
own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from loom_chat_app.adapters.base import Person
from loom_chat_app.admission import Refused
from loom_chat_app.config import IdentityConfig
from loom_chat_app.loom_client import LoomClient, LoomFailure, Retry, bounded
from loom_chat_app.ttl_cache import TtlCache

# How long a confirmed grant is taken as held. Under the bot's `acting_for: strict` an
# answer reads only what the person's live grants allow, so a grant revoked within it
# reaches nothing; without strict acting-for the confirmation holds for all of it.
GRANT_TTL_S: Final = 600.0
GRANT_CACHE_MAX: Final = 10_000
# How long a turn whose grant Loom could not confirm waits before it is checked again.
GRANT_RETRY_S: Final = 30.0


@dataclass(frozen=True)
class Mapped:
    subject: str  # the verified email, case-folded


@dataclass(frozen=True)
class Automation:
    bot_id: str


@dataclass(frozen=True)
class Unmapped:
    platform_user: str


@dataclass(frozen=True)
class Skip:
    """Not a question the app takes: settled with no post."""

    reason: str


Decision = Mapped | Automation | Unmapped | Refused | Skip


def _in_domains(domain: str, domains: list[str]) -> bool:
    """Whether `domain` is one of `domains`: equal to an entry, or for an entry that
    starts with a dot, equal to the rest or a subdomain of it."""
    for entry in domains:
        if domain == entry or (
            entry.startswith(".") and (domain == entry[1:] or domain.endswith(entry))
        ):
            return True
    return False


def decide(person: Person, cfg: IdentityConfig) -> Decision:
    """Who to ask for `person`, by the first rule that holds:

    1. a bot is asked for as the app when `automations` lists it, else skipped;
    2. a deactivated person is refused;
    3. a guest of the workspace is refused;
    4. a person whose email the platform confirmed, in one of `email_domains`, is mapped
       to it, case-folded;
    5. anyone else is refused under `unmapped: refuse`;
    6. and under `unmapped: service` asked for as the app, naming their platform id.

    The email is tested as the platform holds it: folding first would turn a non-ASCII
    address, such as one with a long s or a sharp s, into another person's ASCII one, and
    a header cannot carry one."""
    if person.is_bot:
        if person.bot_id and person.bot_id in cfg.automations:
            return Automation(person.bot_id)
        return Skip("bot")
    if person.deactivated:
        return Refused("revoked", "refused", "deactivated")
    if person.is_guest:
        return Refused("guest_refused", "refused", "guest")
    email = person.email.strip()
    usable = person.email_verified and email.isascii() and email.isprintable()
    local, at, domain = email.casefold().rpartition("@")
    if usable and local and at and _in_domains(domain, cfg.email_domains):
        return Mapped(email.casefold())
    if cfg.unmapped == "refuse":
        return Refused("unmapped", "refused", "outside_domain" if usable and at else "no_email")
    return Unmapped(person.user_id)


class GrantCache(TtlCache[str, bool]):
    """The subjects whose grant Loom confirmed, each for `GRANT_TTL_S`; a refusal is
    never put."""

    def __init__(self) -> None:
        super().__init__(GRANT_TTL_S, GRANT_CACHE_MAX)


async def confirm_grant(
    m: Mapped, loom: LoomClient, cache: GrantCache, *, request_id: str, required: bool
) -> Mapped | Refused | Retry:
    """`m` once Loom confirmed it acts for the person, and under `required` that they
    hold a grant of their own; else the refusal, or a `Retry` when Loom could not answer.

    One `/v1/whoami` acting for the person tells both: `impersonated_by` names the app
    when Loom honours its acting-for, `acted_for_active` is false for a person Loom
    revoked, and `holds_own_grant` whether a grant of the person's own reaches a
    namespace the app answers from. A Loom that sends no `acted_for_active` leaves that
    check to the chat route; one that sends no `holds_own_grant` refuses under
    `required`, and an unread one is asked again. Without `required` nothing is asked:
    the chat route still refuses a person Loom revoked.

    A refusal of the app's own setup, never of the person, reads `unavailable`: Loom
    refused the app's token (`not_authenticated`) or its acting-for header
    (`whoami_refused`: `/v1/whoami` answers 403 only for a header the token may not
    send, never for the person's state), did not act for the person
    (`not_trusted_caller`), or sent no `holds_own_grant` (`contract_too_old`). Any other
    failure that asking again cannot change reads the same, with its code as the reason:
    the SDK refused the app's own credential or the request before sending it, or Loom
    refused the request. Only a retryable failure, such as no answer or no token yet, is
    checked again later."""
    if not required:
        return m
    if cache.get(m.subject) is not None:
        return m
    try:
        who = await loom.whoami(on_behalf_of=m.subject, request_id=request_id)
    except LoomFailure as f:
        if f.retryable:  # no answer came, no token yet, or Loom asked for a wait
            return Retry(GRANT_RETRY_S, "whoami")
        reason = "whoami_refused" if f.status == 403 else bounded(f.code)
        return Refused("unavailable", "error", reason)
    if who.get("authenticated") is not True:
        return Refused("unavailable", "error", "not_authenticated")
    if not who.get("impersonated_by") or who.get("impersonated_by") != who.get("subject"):
        # Loom did not act for the person: the app is not one of its trusted callers.
        return Refused("unavailable", "error", "not_trusted_caller")
    if who.get("acted_for_active") is False:
        return Refused("revoked", "refused", "acted_for_refused")
    if "holds_own_grant" not in who:
        return Refused("unavailable", "error", "contract_too_old")
    held = who["holds_own_grant"]
    if held is None:  # Loom could not read the grants
        return Retry(GRANT_RETRY_S, "whoami")
    if held is not True:
        return Refused("no_grant", "refused", "no_grant")
    cache.put(m.subject, True)
    return m
