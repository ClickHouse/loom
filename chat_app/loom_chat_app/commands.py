"""The commands a direct message runs with no model call: help, sources and status.

A message whose whole text, stripped and with case folded, is one of the configured words
(`ui.commands`) is answered by the app itself, after every check a question passes and in
the same order as the asker's questions. Help reads the configured welcome text and the
words; sources reads the asker's catalogue, acting for them (`catalog`), then the observed
sources they could connect and whether the app may read as them (`observed_section`);
status reads the replica's state and the namespaces the asker's catalogue lists. An asker
Loom refuses to act for gets the refusal a question of theirs gets. Each reads only
read-only ops, stable ones but for the observed sources' listing. The one write is the
sources command's under consented delegation: for a person with no grant it asks Loom
for a fresh consent link (`delegation.consent_link`, which Loom records), and the store
keeps the link's verifier, as after an answer.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

from loom_chat_app import inventory, observed
from loom_chat_app.admission import Refused
from loom_chat_app.catalog import Catalog, CatalogView, Reader
from loom_chat_app.config import ChatAppConfig, CommandWords
from loom_chat_app.delegation import Delegation, Required, Token
from loom_chat_app.loom_client import Asker, LoomClient
from loom_chat_app.private_lines import safe_link
from loom_chat_app.readiness import State
from loom_chat_app.sources import utc_time
from loom_chat_app.store.base import Turn

CommandName = Literal["help", "sources", "status"]
# Every command, in the order the help line names them.
COMMANDS: Final[tuple[CommandName, ...]] = get_args(CommandName)
Status = Literal["normal", "slow", "unavailable"]
# A request Loom refused for want of room this recently makes the status slow.
NO_ROOM_RECENT_S: Final = 300.0


def match(text: str, words: CommandWords) -> CommandName | None:
    """The command whose word is the whole message, stripped and with case folded; None
    for anything else, so "help me", "help?" and "" are questions."""
    said = text.strip().casefold()
    if not said:
        return None
    return next((cmd for cmd in COMMANDS if getattr(words, cmd).casefold() == said), None)


def words_line(words: CommandWords) -> str:
    """The help reply's line of the command words that are on."""
    on = [word for cmd in COMMANDS if (word := getattr(words, cmd))]
    return inventory.text("command_words", {"words": ", ".join(on)})


def help_vars(cfg: ChatAppConfig) -> dict[str, str]:
    return {
        "welcome": cfg.ui.welcome_text,
        "commands": words_line(cfg.ui.commands),
        "help": inventory.help_text(cfg.ui.help_pointer),
    }


def status_state(state: State, cfg: ChatAppConfig, *, no_room: bool) -> Status:
    """Whether answers run now: unavailable while a readiness check fails; slow while a
    turn has waited for a slot over half of `limits.queue_wait_s`, or when Loom refused a
    request for want of room lately (`no_room`); else normal."""
    # The runner's not-ready gate answers a command before it runs: this holds only when
    # a readiness pass ended in between.
    if not state.ready:
        return "unavailable"
    if no_room or state.slot_wait_s > cfg.limits.queue_wait_s / 2:
        return "slow"
    return "normal"


def status_vars(status: Status, view: CatalogView | None) -> dict[str, str]:
    """The status reply's vars: the state's words, and the namespaces of the answer set
    the asker's catalogue lists a source of, so none the asker cannot read is named."""
    state = inventory.words("command_status")[status]
    if view is None or not view.namespaces:
        return {"state": state, "answer_set": inventory.text("status_answer_set_unread", {})}
    named = inventory.text("status_answer_set", {"namespaces": ", ".join(view.namespaces)})
    return {"state": state, "answer_set": named}


async def run(
    cmd: CommandName,
    reader: Reader,
    *,
    cfg: ChatAppConfig,
    catalog: Catalog,
    state: State,
    loom: LoomClient,
    request_id: str,
) -> tuple[str, dict[str, str]] | Refused:
    """The command's reply to `reader`: its inventory entry and vars; or the refusal
    when Loom refuses to act for the asker."""
    if cmd == "help":
        return "command_help", help_vars(cfg)
    view = await catalog.view(reader, request_id=request_id)
    if isinstance(view, Refused):
        return view
    if cmd == "status":
        no_room = loom.no_room_within(NO_ROOM_RECENT_S)
        return "command_status", status_vars(status_state(state, cfg, no_room=no_room), view)
    if view is None:
        return "command_sources_unavailable", {"request_id": request_id}
    if not view.cards:
        return "command_sources_none", {"help": inventory.help_text(cfg.ui.help_pointer)}
    return "command_sources", catalog.sources_vars(view)


def consent_date(consent_expires_at: str) -> str:
    """The day a consent ends, `YYYY-MM-DD` in UTC; the value as Loom sent it when it does
    not parse."""
    when = utc_time(consent_expires_at)
    return when.date().isoformat() if when is not None else consent_expires_at


def observed_line(cfg: ChatAppConfig, source: observed.ObservedSource, *, known: bool) -> str:
    """A source's line in the sources command, with the dashboard's page where the asker
    connects it when it may be linked. With their state `known`, as under their token:
    connected while they present or wait to be listed, else not connected. Acting for
    them Loom tells no state, so the line shows none."""
    vars = {"name": source.name, "kind": source.kind}
    if known and source.presented:
        return inventory.text("sources_observed_connected", vars)
    if link := observed.connect_link(cfg, source):
        entry = "sources_observed_unconnected" if known else "sources_observed_unknown"
        return inventory.text(entry, vars | {"link": link})
    entry = "sources_observed_unconnected_nolink" if known else "sources_observed_unknown_nolink"
    return inventory.text(entry, vars)


async def observed_section(
    turn: Turn,
    asker: Asker,
    *,
    cfg: ChatAppConfig,
    delegation: Delegation,
    state: State,
    listings: observed.Listings,
) -> tuple[str, dict[str, str]] | None:
    """The sources command's second message for a person: the observed sources they
    could present to and whether the app may read as them. With their consent the
    listing reads under their token, and each source says whether they present; without
    it, acting for them, which lists only the sources on collections both the app and
    they read and tells no state, beside a fresh consent link, asked for even when the
    consent line went out within the interval, since they asked. A listing that failed
    is said in its place, never as no source; a Loom that does not list by presenter
    leaves the message out (None), as it does for anyone but a person."""
    if asker.kind != "person":
        return None
    member = (turn.platform, turn.workspace, turn.requester)
    bearer = None
    consent: tuple[str, dict[str, str]]
    if state.delegation.ready:
        got = await delegation.token_for_turn(turn, asker.subject, fresh_link=True)
        if isinstance(got, Token):
            bearer = got.access_token
            consent = ("sources_consent_live", {"date": consent_date(got.consent_expires_at)})
        elif isinstance(got, Required) and safe_link(got.consent_link):
            consent = ("sources_consent_none", {"link": got.consent_link})
        else:
            # The exchange or the store failed, or Loom signed no link to show.
            consent = ("sources_consent_unreachable", {})
    elif state.delegation.detail == "unread":
        consent = ("sources_consent_unreachable", {})
    else:
        consent = ("sources_consent_unavailable", {})
    try:
        if bearer is not None:
            found = await listings.delegated(member, bearer, request_id=turn.request_id)
        else:
            found = await listings.acting_for(member, asker, request_id=turn.request_id)
    except observed.ListingUnavailable:
        return "sources_unavailable_line", {}
    if found is None:
        return None
    known = bearer is not None
    lines = [observed_line(cfg, s, known=known) for s in found.sources] or [
        inventory.text("sources_observed_none", {})
    ]
    return "sources_observed_heading", {
        "sources": "\n".join(lines),
        "consent": inventory.text(*consent),
    }
