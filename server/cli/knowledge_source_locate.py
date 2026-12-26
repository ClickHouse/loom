"""`loom knowledge source locate`: where Loom stands on links or stored addresses
(`knowledge.source.locate`), as the token's principal, an admin of the namespace. The text
form prints each entry, then a line per document it names: the state, the source, the
address, the reason, the rule and the keep-out entries that hold the address; a document
in an item the caller is not admitted to prints its source and how current the source's
listing is. An entry that names no document prints what to give instead, the source
kinds whose link forms do not read it and the sources whose spec reads no link pattern.
`--json` prints the answer whole. The command exits 0 on an answer and 1 on a refusal;
the server, the token and every refusal are `server.cli.knowledge_source._call`'s."""

from __future__ import annotations

import argparse
from typing import Any

from server.cli.knowledge_source import _call, _common, _one_line

_HELP = (
    "Print where Loom stands on links or stored addresses: each document an entry names, "
    "with its source, state, address, reason, rule and the person erasures that keep it "
    "out. Read from stored state, with no upstream call; a namespace admin may "
    "(knowledge.source.locate)."
)
# A cell the answer leaves empty prints as this, so that the columns stay in place.
_EMPTY = "-"
# The lists an unrecognised entry names, each printed on its line after its label.
_UNRECOGNISED_LISTS = (
    ("kinds whose link forms do not read it", "kinds_not_reading"),
    ("sources with no link pattern", "sources_without_pattern"),
)


def register_knowledge_source_locate_cli(ssub: Any) -> None:
    parser = ssub.add_parser("locate", help=_HELP, description=_HELP)
    _common(parser)
    parser.add_argument(
        "entries",
        nargs="+",
        metavar="ENTRY",
        help="A link or a document's stored address; up to 20, answered in order",
    )
    parser.add_argument(
        "--source", default="", metavar="NAME", help="Look only at this source of the namespace"
    )
    parser.add_argument("--json", action="store_true", help="Print the answer as JSON")
    parser.set_defaults(func=_cmd_locate)


def _cell(value: Any) -> str:
    """A value kept on its line (`_one_line`), or `_EMPTY` for none."""
    return _one_line(str(value)) if value not in (None, "") else _EMPTY


def _holders(held: list[dict[str, Any]]) -> str:
    """Each keep-out entry as its id and date, and `(turns)` for one that keeps out only
    the person's turns of a document that stays stored."""
    shown = [
        f"{_cell(h.get('entry_id'))} {_cell(str(h.get('created_at') or '')[:10])}"
        + ("" if h.get("whole") else " (turns)")
        for h in held
    ]
    return ", ".join(shown) or _EMPTY


def match_line(match: dict[str, Any]) -> str:
    """One document of an answer, its cells tab-separated: a document in an item the
    caller is not admitted to has no address, and its listing state stands as its reason."""
    if not match.get("state"):
        listing = f"listing {_cell(match.get('listing_state'))}"
        return "\t".join(
            ("not admitted", _cell(match.get("source")), _EMPTY, listing, _EMPTY, _EMPTY)
        )
    cells = (
        match.get("state"),
        match.get("source"),
        match.get("address"),
        match.get("reason"),
        match.get("rule_id"),
    )
    return "\t".join([*(_cell(c) for c in cells), _holders(list(match.get("holders") or []))])


def entry_lines(entry: dict[str, Any]) -> list[str]:
    """An answered entry: itself, then a line per document or what it names instead."""
    lines = [_one_line(str(entry.get("entry", "")))]
    lines += [f"  {match_line(m)}" for m in entry.get("matches") or []]
    if entry.get("more"):
        lines.append("  more documents match; give a document's address to see it alone")
    unrecognised = entry.get("unrecognised")
    if isinstance(unrecognised, dict):
        lines.append(f"  {_one_line(str(unrecognised.get('message', '')))}")
        for label, key in _UNRECOGNISED_LISTS:
            named = [_one_line(str(n)) for n in unrecognised.get(key) or []]
            if named:
                lines.append(f"  {label}: {', '.join(named)}")
    return lines


def _cmd_locate(args: argparse.Namespace) -> int:
    def show(out: dict[str, Any]) -> None:
        for entry in out.get("entries") or []:
            for line in entry_lines(entry):
                print(line)

    body: dict[str, Any] = {"entries": list(args.entries)}
    if args.source:
        body["source"] = args.source
    if args.json:
        return _call(args, "knowledge.source.locate", body)
    return _call(args, "knowledge.source.locate", body, show=show)


__all__ = ["entry_lines", "match_line", "register_knowledge_source_locate_cli"]
