"""The commands a direct message runs with no model call: help, sources and status.

A message whose whole text, stripped and with case folded, is one of the configured words
(`ui.commands`) is answered by the app itself, after every check a question passes and in
the same order as the asker's questions. Help reads the configured welcome text and the
words; sources reads the asker's catalogue, acting for them (`catalog`); status reads the
replica's state and the namespaces the asker's catalogue lists. None of them writes, and
each reads only stable, read-only ops.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal, get_args

from loom_chat_app import inventory
from loom_chat_app.catalog import Catalog, CatalogView, Reader
from loom_chat_app.config import ChatAppConfig, CommandWords
from loom_chat_app.readiness import State

CommandName = Literal["help", "sources", "status"]
# Every command, in the order the help line names them; none writes.
COMMANDS: Final[tuple[CommandName, ...]] = get_args(CommandName)
Status = Literal["normal", "slow", "unavailable"]
# An OVERLOADED or RATE_LIMITED answer from Loom this recent makes the status slow.
OVERLOADED_RECENT_S: Final = 300.0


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


def status_state(
    state: State, last_overloaded_at: datetime | None, cfg: ChatAppConfig, *, now: datetime
) -> Status:
    """Whether answers run now: unavailable while a readiness check fails; slow while the
    oldest due turn has waited over half of `limits.queue_wait_s`, or Loom refused an
    answer for want of room in the last `OVERLOADED_RECENT_S`; else normal."""
    if not state.ready:
        return "unavailable"
    if state.store_lag_s > cfg.limits.queue_wait_s / 2:
        return "slow"
    if last_overloaded_at is not None:
        if (now - last_overloaded_at).total_seconds() <= OVERLOADED_RECENT_S:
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
    last_overloaded_at: datetime | None,
    now: datetime,
    request_id: str,
) -> tuple[str, dict[str, str]]:
    """The command's reply to `reader`: its inventory entry and vars."""
    if cmd == "help":
        return "command_help", help_vars(cfg)
    view = await catalog.view(reader, request_id=request_id)
    if cmd == "status":
        status = status_state(state, last_overloaded_at, cfg, now=now)
        return "command_status", status_vars(status, view)
    if view is None:
        return "command_sources_unavailable", {"request_id": request_id}
    if not view.cards and not view.waiting:
        return "command_sources_none", {"help": inventory.help_text(cfg.ui.help_pointer)}
    return "command_sources", catalog.sources_vars(view)
