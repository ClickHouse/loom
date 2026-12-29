"""Own-only connection operations, independent of namespace administration."""

from typing import Literal, cast

from server.auth.context import current_auth
from server.core import request_work
from server.core.ch import sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import ValidationError
from server.core.secrets_at_rest import unseal
from server.knowledge.api.models_connections import (
    ConnectionDisconnectInput,
    ConnectionDisconnectOutput,
    ConnectionEntry,
    ConnectionListInput,
    ConnectionListOutput,
)
from server.knowledge.app import connected_accounts as accounts
from server.knowledge.app import mirrors, source_covering
from server.knowledge.domain.connected_accounts import EMAIL_PURPOSE, KINDS
from server.knowledge.domain.sources import json_object
from server.knowledge.store import connected_accounts as store
from server.knowledge.store import sources as source_store
from server.observability import degradations
from server.settings import settings


def connect_url(kind: str) -> str:
    """The dashboard page where the caller connects an account of `kind`."""
    return f"{settings.public_base_url.rstrip('/')}/settings/connected-accounts?kind={kind}"


def _connect_available(kind: str) -> bool:
    try:
        accounts.client(kind)
    except ValidationError:  # an unconfigured provider is the only refusal it raises
        return False
    return True


async def handle_connection_list(input: ConnectionListInput) -> ConnectionListOutput:
    org, subject = await accounts.own_subject(current_auth())
    if org != input.org:
        raise accounts.unavailable()
    found = {account.kind: account for account in await store.owned([subject], org=org)}
    covered = await _covered(org, subject)
    entries = []
    for kind in sorted(KINDS):
        account = found.get(kind)
        connected = account is not None and await accounts.available(account)
        entries.append(
            ConnectionEntry(
                kind=cast(Literal["gdrive", "notion", "linear"], kind),
                connected=connected,
                connect_available=_connect_available(kind),
                stored=account is not None and account.active,
                account_email=(unseal(EMAIL_PURPOSE, account.account_email_enc, warn=False) or None)
                if connected and account is not None
                else None,
                scopes=list(account.scopes) if connected and account is not None else [],
                connect_url=connect_url(kind),
                covered=covered.get(kind),
            )
        )
    return ConnectionListOutput(connections=entries)


async def _covered(org: str, subject: str) -> dict[str, int]:
    """{kind: the items `subject`'s active connected sources of the kind left to a central
    copy at their last complete turns} (`source_covering.COVERED_KEY`), each read from the
    source's own sync state under its namespace's live mirror, where its turns write it, as
    inspect reads it (`mirrors.live_mirrors`): three statements whatever the count. The read
    of a mirror marks the request, as inspect's does; an unbound direct call reads none. A
    kind none of whose sources counted any is absent, and every kind when a read fails,
    which is noted."""
    try:
        with private_work(), sequential_reads():
            owned = [
                s
                for s in await source_store.connected_sources(org, subject)
                if s.active and s.kind in source_covering.TENANT_KINDS
            ]
            if not owned:
                return {}
            homes = await mirrors.live_mirrors(org, sorted({s.namespace for s in owned}))
            keys = {(homes[s.namespace], s.source_id): s for s in owned if s.namespace in homes}
            if not keys or not request_work.mark_mirrored():
                return {}
            states = await source_store.read_states_of(org, {k: k[1] for k in keys})
    except Exception as e:  # noqa: BLE001 — the counts must not fail the caller's own list
        degradations.partial("connection.list", "covered_unread", e)
        return {}
    out: dict[str, int] = {}
    for key, state in states.items():
        n = json_object(state.get("detail", "")).get(source_covering.COVERED_KEY)
        if type(n) is int and n >= 0:
            out[keys[key].kind] = out.get(keys[key].kind, 0) + n
    return out


async def handle_connection_disconnect(
    input: ConnectionDisconnectInput,
) -> ConnectionDisconnectOutput:
    org, subject = await accounts.own_subject(current_auth())
    if org != input.org:
        raise accounts.unavailable()
    await accounts.disconnect(org, subject, input.kind)
    return ConnectionDisconnectOutput(disconnected=True)
