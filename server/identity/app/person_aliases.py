"""person.alias_add / person.alias_remove / person.alias_confirm handlers: a person's
email aliases (`server.auth.alias_rows`).

An org admin enters an alias for a person with an active account and a verified email,
`pending`, and removes one whatever the state of the person's account. Only the person proves
it: `alias_confirm` answers the person's own sign-in session, over HTTP, a ticket the
dashboard posts to the proof page (`server.auth.alias_proof`). An alias id that is not one of
the caller's own pending aliases is answered as a missing one.
"""

from __future__ import annotations

import json
from typing import Any

from server.auth import alias_proof, alias_rows, aliases
from server.auth.context import current_auth
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.core.listed_names import quoted_name
from server.identity.api.models_aliases import (
    AliasAddInput,
    AliasAddOutput,
    AliasConfirmInput,
    AliasConfirmOutput,
    AliasRemoveInput,
    AliasRemoveOutput,
    PersonAlias,
)
from server.identity.app import me_callers
from server.identity.app.org_admin import caller, one_org
from server.observability import audit, invocation

_NOT_THE_PERSON = (
    "only the person confirms their alias, from their own sign-in session in the dashboard "
    "(Settings → Connected accounts)"
)


def entry(row: alias_rows.AliasRow) -> PersonAlias:
    return PersonAlias(
        alias_id=row.alias_id,
        address=row.address,
        state=row.state,  # type: ignore[arg-type]
        origin=row.origin,  # type: ignore[arg-type]
        proved_at=row.proved_at,
    )


def _address(value: str) -> str:
    address = value.lower()
    if why := alias_rows.address_refusal(address):
        raise ValidationError(f"{quoted_name(value)}: {why}")
    return address


async def _person(org: str, person: str) -> str:
    """The login handle of the active account with a verified email that `person` names (its
    handle or that email)."""
    handle = await aliases.verified_owner(org, person)
    if handle is None:
        raise NotFoundError(
            f"{quoted_name(person)} names no person in org {quoted_name(org)} with an active "
            "account and a verified email"
        )
    return handle


async def handle_add(input: AliasAddInput) -> AliasAddOutput:
    one_org(input.org)
    address = _address(input.address)
    person = await _person(input.org, input.person)
    row, changed = await alias_rows.claim(
        input.org, person, address, entered_by=caller(input.org)[0]
    )
    return AliasAddOutput(person=person, alias=entry(row), changed=changed)


async def handle_remove(input: AliasRemoveInput) -> AliasRemoveOutput:
    one_org(input.org)
    row = await alias_rows.remove(input.org, input.person, input.address)
    input._holder = row.person if row is not None else ""
    return AliasRemoveOutput(removed=row is not None)


async def handle_confirm(input: AliasConfirmInput) -> AliasConfirmOutput:
    auth = current_auth()
    person = alias_proof.person_of(auth)
    if not person or auth is None or auth.org != input.org:
        raise AuthInsufficientError(_NOT_THE_PERSON)
    if invocation.call_transport() != "http":
        raise AuthInsufficientError(_NOT_THE_PERSON)
    await alias_rows.require_fleet()
    mine = await alias_rows.own(input.org, await me_callers.lowered_aliases(input.org, person))
    row = next(
        (r for r in mine if r.alias_id == input.alias_id and r.state == alias_rows.PENDING), None
    )
    if row is None:
        raise NotFoundError("no pending alias of yours has this id")
    return AliasConfirmOutput(
        ticket=alias_proof.ticket(input.org, row.person, row.alias_id),
        expires_in_s=alias_proof.TICKET_TTL_S,
    )


# The labels of the keyed hashes an alias's audit rows hold its address and its person as
# (`audit.keyed`): protocol constants, since another label gives every stored row another
# value.
ALIAS_AUDIT_LABEL = b"person-alias-audit"
PERSON_AUDIT_LABEL = b"person-alias-audit-person"


def _in_org(org: str, value: str) -> str:
    """The compact JSON `[org, value]`, the value in lower case: what an alias's audit rows
    key, bound to the org."""
    return json.dumps([org, value.lower()], separators=(",", ":"), ensure_ascii=False)


def address_hmac(org: str, address: str) -> str:
    """The keyed hash an alias's audit rows hold `address` as: `audit.keyed` of the compact
    JSON `[org, address]`, the address in lower case as the alias is stored, so an add's
    row and its removal's hold one value however each call spelled it. The rows are filed
    under the org's `-` and outlive an erasure, so an unkeyed hash would let any reader
    confirm a guessed address. The org is in the hashed value because only an org admin
    makes the server hash a chosen address there, by adding or removing that alias, which
    writes a row naming them; a guess hashed in another org matches no row of this one."""
    return audit.keyed(ALIAS_AUDIT_LABEL, _in_org(org, address))


def person_hmac(org: str, handle: str) -> str:
    """The keyed hash an alias's audit rows hold the person as: `audit.keyed` of the compact
    JSON `[org, handle]`, the person's login handle in lower case, so one person's rows
    hold one value whichever spelling each call named them by. Keyed and bound to the org
    as the address is (`address_hmac`), under a label of its own: a handle is often an
    email address."""
    return audit.keyed(PERSON_AUDIT_LABEL, _in_org(org, handle))


def _alias_subject(input: Any, response: Any, outcome: str, handle: str) -> dict[str, Any]:
    """The person as `{"hmac"}` of `handle` (`person_hmac`), the address as `{"hmac"}`
    (`address_hmac`), and the answer's `outcome`: the row names neither in clear."""
    return {
        **audit.input_subject(input),
        "person": {"hmac": person_hmac(input.org, handle)},
        "address": {"hmac": address_hmac(input.org, input.address)},
        outcome: response.get(outcome),
    }


def add_audit_subject(input: AliasAddInput, response: Any) -> dict[str, Any]:
    """What person.alias_add's audit row records: the keyed hashes of the person, by the
    login handle the call answered, and of the address, and `changed`, false when the
    person already held the alias."""
    return _alias_subject(input, response, "changed", response["person"])


def remove_audit_subject(input: AliasRemoveInput, response: Any) -> dict[str, Any]:
    """What person.alias_remove's audit row records: `removed`, false when the person held
    no such alias, and the person and the address: as the add's row holds them (the keyed
    hashes of the login handle that held the alias and of the address) when the call
    removed the alias, else null. Together they named no alias, so each is text the caller
    typed, as every name that matched nothing is (`audit.named_if`)."""
    if response.get("removed") is not True:
        nothing = {"person": None, "address": None, "removed": response.get("removed")}
        return {**audit.input_subject(input), **nothing}
    return _alias_subject(input, response, "removed", input._holder)
