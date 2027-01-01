"""The commands a direct message runs with no model call: help, sources and status.

A message whose whole text, stripped and with case folded, is one of the configured words
(`ui.commands`) is answered by the app itself, after every check a question passes and in
the same order as the asker's questions. Help reads the configured welcome text and the
words; sources reads the asker's catalogue, acting for them (`catalog`); status reads the
replica's state and the namespaces the asker's catalogue lists. An asker Loom refuses to
act for gets the refusal a question of theirs gets. None of them writes, and each reads
only stable, read-only ops.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

from loom_chat_app import inventory
from loom_chat_app.admission import Refused
from loom_chat_app.catalog import Catalog, CatalogView, Reader
from loom_chat_app.config import ChatAppConfig, CommandWords
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import State

CommandName = Literal["help", "sources", "status"]
# Every command, in the order the help line names them; none writes.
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
