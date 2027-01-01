"""`loom erasure speaker preview`: where one person's words and items are across sources;
`loom erasure request` (`loom.cli_erasure_saga`) erases what is filed under a user id or
namespaces, and `export` and `speaker export` (`loom.cli_erasure_export`) write what Loom
holds for them or for the person a saved preview found into one file; `loom erasure speaker
erase`, `status` and `list` erase what a saved preview answered and follow the erasures;
`loom erasure suppressions` (`loom.cli_erasure_suppressions`) lists the words they keep out
of later syncs and removes an entry.

  loom erasure speaker preview --namespace eng --email ana@acme.com [--speaker-name "Ana R."]... [--save ana.json]
  loom erasure speaker preview --all-namespaces --email ana@acme.com
  loom erasure speaker preview --namespace code-app --email ana@acme.com --upstream-id github:octo
  loom erasure speaker preview --from-preview ana.json --speaker-name "Ana R." --skip-document eng/ADDRESS --save ana.json
  loom erasure speaker preview --from-preview ana.json --leave-out-slack-user-id U0123ABC --save ana.json
  loom erasure speaker preview --unchecked-from ana.json --save ana-2.json
  loom erasure speaker preview --from-preview ana.json --add-rows rows.json --skip-document eng/MEMORY_ID --save ana.json
  loom erasure speaker export --preview-file ana.json --out ana-export.json
  loom erasure export --user-id u-42 --out u-42.json

Lists, per namespace, the documents and turns that match the person (by email, Slack
member id, account or name) in meetings, chats and written threads, each account matched
with how it was found, a repository's change-history rows by the person's login, the
mirrors of per-item sources, what could not be checked and why, names the person may
appear under, titles that name them, documents on legal hold, the decisions that quote
or name them, and the documents, memories and shadow rows built from their items that
quote or name them. Nothing is changed: the server keeps a record of what it listed
(hashes, no text) for the erasure to read, and one audit row with the identifiers hashed;
the matched accounts are printed for you and stored nowhere. A Slack member id found from
the email that is not this person's is left out with --leave-out-slack-user-id. Each
document line ends with its NS/ADDRESS, the token --skip-document takes to leave that document out
of a later preview. --save writes the request and answer to a file only you can read;
--from-preview reads one back and previews again with what the flags add.
--unchecked-from reads one back and previews the next 500 namespaces it did not check,
for the same person; the answer, and the file --save writes, list the rest as not
checked, so further previews reach every namespace once.
After the preview it prints the identifier search, a shell script over the forms that
name the person, which writes rows.json; --add-rows reads that file, and each row found
is read again and listed with the lines that name the person and what the erasure does
with it. --skip-document NS/ADDRESS or NS/MEMORY_ID leaves an added row out too, as its
line ends (a token that names no added row is a usage error, with nothing saved), and
--from-preview carries the saved preview's added rows and leave-outs.
Needs admin on each namespace (an org admin for several, or for --all-namespaces).
--json prints the server's answer and no lines. Exit 0 on an answer, 1 when the server
refuses, 2 on a usage error.
"""  # noqa: E501 — the usage lines are the commands as typed

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from loom import cli_erasure_export, cli_erasure_saga, cli_erasure_suppressions, cli_output
from loom._address import server_shown
from loom.cli_curator import _line, _session, _session_options
from loom.cli_docs import _escaped
from loom.cli_erasure_saga import DERIVED_NOUNS
from loom.erasure import (
    CHAT_KIND,
    MAX_ADDED_PAGES,
    added_pages,
    read_added_file,
    search_commands,
)
from loom.errors import LoomError, NotAppliedError

if TYPE_CHECKING:
    from loom.erasure import ErasureClient

OP: Final = "erasure.speaker_preview"
SAVE_VERSION: Final = 1
MAX_NAMESPACES: Final = 500  # the namespaces one preview names
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 5000
_BASIS: Final[Mapping[str, str]] = {
    "email": "email",
    "uid": "account",
    "slack_id": "Slack ID",
    "name_only": "name only",
}
_ITEM_NOUNS: Final[Mapping[str, tuple[str, str]]] = {
    "meeting_transcript": ("transcript", "transcripts"),
    "slack_thread": ("Slack thread", "Slack threads"),
    "slack_channel_day": ("Slack channel day", "Slack channel days"),
    "issue_thread": ("issue", "issues"),
}
# How a matched account was found.
_STEPS: Final[Mapping[str, str]] = {
    "email": "found from the email (stored beside it, or in the participant's stored identity)",
    "slack_id": "found from the email by the workspace",
    "supplied": "given",
}
_ROW_KINDS: Final[Mapping[str, str]] = {
    "change": "change",
    "review_comment": "review comment on",
    "issue": "issue",
    "read_back": "description read back of",
}
_NO_DISPLAY_NAME: Final = (
    "no display name in the turns this preview lists or from the chat source for this member "
    "id; give the name others mention them by as a --speaker-name"
)
_SEP: Final = "  "
# The note of an answer that left out added rows behind a grant it could not read
# (`degraded`, as the server words it).
_ADDED_UNCHECKED: Final = "erasure: added_rows_unchecked"


def _limit(value: str) -> int:
    n = int(value)
    if not 1 <= n <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"--limit takes 1 to {MAX_LIMIT}")
    return n


_PREVIEW_HELP: Final = (
    "List where one person's words and items are across sources (erasure.speaker_preview): "
    "the accounts matched and the step that found each, the documents with the person's "
    "turns, what could not be checked, a repository's change-history rows by their login and "
    "the mirrors of per-item sources. Nothing in the sources changes. Needs admin on each "
    "namespace (an org admin for several, or for --all-namespaces). Exit 0 on an answer; 1 "
    "when the server refuses or does not answer; 2 on a usage error."
)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "erasure",
        help="erase and export a user id's or namespaces' data, and one person's words",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="erasure_cmd", required=True)
    speaker = cmds.add_parser("speaker", help="a person's words and items across sources")
    speaker_cmds = speaker.add_subparsers(dest="speaker_cmd", required=True)
    preview = speaker_cmds.add_parser(
        "preview", help="list where the person's words are", description=_PREVIEW_HELP
    )
    where = preview.add_mutually_exclusive_group()
    where.add_argument(
        "--namespace", action="append", default=[], help="a namespace to search (repeatable)"
    )
    where.add_argument(
        "--all-namespaces",
        action="store_true",
        help="every namespace with meetings, chats or the person's change history, the first "
        "500 by name (org admin)",
    )
    where.add_argument(
        "--unchecked-from",
        metavar="FILE",
        help="a file --save wrote: preview the next 500 namespaces it did not check",
    )
    preview.add_argument(
        "--email", action="append", default=[], help="the person's email (repeatable)"
    )
    preview.add_argument(
        "--slack-user-id",
        action="append",
        default=[],
        help="the person's Slack member id, U… (repeatable; usually found from the email)",
    )
    preview.add_argument(
        "--speaker-name",
        action="append",
        default=[],
        help="a name exactly as transcripts show it (repeatable)",
    )
    preview.add_argument(
        "--upstream-id",
        action="append",
        default=[],
        metavar="KIND:ID",
        help="the person's account in a source that names authors by account, as the source "
        "writes it: a code-host login (github:octo) or a user id (github:id:<number>, "
        "linear:<user id>, notion:<user id>) (repeatable)",
    )
    preview.add_argument(
        "--leave-out-slack-user-id",
        action="append",
        default=[],
        metavar="ID",
        help="a Slack member id the preview matched that is not this person's, such as "
        "another member's account under a reused email: it matches no document, though one "
        "that stores the email beside it still matches by the email, and the erasure leaves "
        "it out (repeatable)",
    )
    preview.add_argument(
        "--from-preview", metavar="FILE", help="a file --save wrote: preview it again"
    )
    preview.add_argument(
        "--skip-document",
        action="append",
        default=[],
        metavar="NS/ADDRESS",
        help="leave this document out, as a document line ends, or an added row, by "
        "NS/ADDRESS or NS/MEMORY_ID as its line ends (repeatable)",
    )
    preview.add_argument(
        "--add-rows",
        metavar="FILE",
        help="the identifier search's file (rows.json): list and erase the documents and "
        "memories it found that name the person",
    )
    preview.add_argument(
        "--limit",
        type=_limit,
        default=DEFAULT_LIMIT,
        help=f"document and title lines printed, 1 to {MAX_LIMIT} (default {DEFAULT_LIMIT})",
    )
    preview.add_argument(
        "--save", metavar="FILE", help="write the request and answer here, readable by you only"
    )
    preview.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(preview)
    cli_erasure_saga.add_erase_parser(speaker_cmds)
    cli_erasure_export.add_speaker_export_parser(speaker_cmds)
    cli_erasure_saga.add_saga_parsers(cmds)
    cli_erasure_suppressions.add_parsers(cmds)


# ============================================================
# The request
# ============================================================


def _read_saved(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    if not isinstance(saved, dict) or saved.get("v") != SAVE_VERSION:
        raise ValueError(f"{path}: not a preview file --save wrote")
    return saved


def _earlier(answer: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The turn hashes and revision of each document a saved answer listed."""
    hashes: dict[str, dict[str, list[str]]] = {}
    revisions: dict[str, dict[str, int]] = {}
    for block in answer.get("namespaces") or []:
        ns = str(block.get("namespace"))
        for d in block.get("documents") or []:
            hashes.setdefault(ns, {})[d["source_uri"]] = list(d.get("turn_sha256s") or [])
            revisions.setdefault(ns, {})[d["source_uri"]] = int(d.get("revision") or 0)
    return hashes, revisions


def _skip(token: str) -> tuple[str, str]:
    ns, sep, address = token.partition("/")
    if not sep or not ns or not address:
        raise ValueError(
            f"--skip-document {token!r}: give NS/ADDRESS or NS/MEMORY_ID as its line ends"
        )
    return ns, address


def _added(values: Sequence[str], more: Sequence[str]) -> list[str]:
    """`values` then each of `more` not already among them."""
    out = list(values)
    out += [v for v in more if v not in out]
    return out


def _unchecked(saved: Mapping[str, Any]) -> list[str]:
    """The namespaces a saved preview did not check."""
    return [str(ns) for ns in (saved.get("answer") or {}).get("unchecked_namespaces") or []]


def build_request(args: argparse.Namespace) -> dict[str, Any]:
    """The preview's body: a saved preview's, if any, with what the flags add. ValueError
    for a usage error. `unchecked_rest`: the namespaces the saved preview did not check
    and this one does not name, which its answer keeps as not checked, so later previews
    reach each once; an org-wide preview finds its own. `carried_notes`: the saved
    answer's note that a grant left added rows out of its list, which no page carries,
    repeated on the answer."""
    body: dict[str, Any] = {"namespaces": [], "identifiers": {}, "selection": {}}
    rest: list[str] = []
    if args.unchecked_from:
        if args.from_preview:
            raise ValueError("give --from-preview or --unchecked-from, not both")
        saved = _read_saved(args.unchecked_from)
        if not (rest := _unchecked(saved)):
            raise ValueError(
                f"{args.unchecked_from}: the preview checked every namespace it was asked for"
            )
        body["identifiers"] = dict((saved.get("request") or {}).get("identifiers") or {})
        body["namespaces"] = rest[:MAX_NAMESPACES]
    if args.from_preview:
        saved = _read_saved(args.from_preview)
        request = saved.get("request") or {}
        body["namespaces"] = list(request.get("namespaces") or [])
        body["identifiers"] = dict(request.get("identifiers") or {})
        body["selection"] = {ns: dict(d) for ns, d in (request.get("selection") or {}).items()}
        body["earlier"], body["earlier_revisions"] = _earlier(saved.get("answer") or {})
        rest = _unchecked(saved)
    if args.all_namespaces:
        body["namespaces"] = ["*"]
    elif args.namespace:
        body["namespaces"] = _added(body["namespaces"], args.namespace)
    if not body["namespaces"]:
        raise ValueError("name the namespaces: --namespace NS (repeatable) or --all-namespaces")
    named = set(body["namespaces"])
    body["unchecked_rest"] = [] if "*" in named else [ns for ns in rest if ns not in named]
    ids = body["identifiers"]
    for key, flag in (
        ("emails", args.email),
        ("slack_user_ids", args.slack_user_id),
        ("speaker_names", args.speaker_name),
        ("upstream_ids", args.upstream_id),
        ("left_out_slack_user_ids", args.leave_out_slack_user_id),
    ):
        ids[key] = _added(ids.get(key) or [], flag)
    if not any(v for key, v in ids.items() if key != "left_out_slack_user_ids"):
        raise ValueError(
            "name the person: --email, --slack-user-id, --upstream-id or --speaker-name"
        )
    pages: list[dict[str, Any]] = []
    left_out: list[str] = []
    answered: set[str] = set()
    if args.from_preview:
        answer = saved.get("answer") or {}
        answered = _answered(answer)
        pages = _carried_pages(answer)
        left_out = list((saved.get("request") or {}).get("added_left_out") or [])
        body["carried_notes"] = [
            str(n) for n in answer.get("degraded") or [] if str(n).startswith(_ADDED_UNCHECKED)
        ]
    if args.add_rows:
        pages += read_added_file(args.add_rows)
    # The namespaces the preview searches, as far as they are known before its answer:
    # those it names, or under ["*"] those the saved answer answered.
    searched = answered if "*" in named else named
    body["added_rows"] = pages
    body["added_left_out"], unselected = _skipped(args.skip_document, pages, searched, left_out)
    body["selection"] = _unselected(body["selection"], unselected)
    return body


def _skipped(
    tokens: Sequence[str],
    pages: Sequence[Mapping[str, Any]],
    searched: Collection[str],
    left_out: Sequence[str],
) -> tuple[list[str], list[tuple[str, str]]]:
    """(`left_out` with each of `tokens` that names an added row, the documents of
    `tokens` to leave out of the selection): each token that names a document, but for
    an added document of a namespace `searched` does not hold."""
    documents, memories = _added_keys(pages)
    added_left_out = list(left_out)
    unselected: list[tuple[str, str]] = []
    for token in tokens:
        ns, key = _skip(token)
        added = (ns, key) in documents
        if added or key in memories:
            added_left_out = _added(added_left_out, [token])
        # A document the preview finds itself and the search file also holds is listed as
        # covered by its selection, which only a selection leave-out reaches: an added
        # document of a namespace the preview searches is left out of both (`run` previews
        # again with one only the answer shows covered). A selection naming a namespace
        # the preview does not search is refused, and a memory id names no document.
        if key not in memories and (not added or ns in searched):
            unselected.append((ns, key))
    return added_left_out, unselected


def _unselected(
    selection: Mapping[str, Mapping[str, list[str]]], documents: Iterable[tuple[str, str]]
) -> dict[str, dict[str, list[str]]]:
    """A copy of `selection` that leaves out each of `documents` (`[]` names it)."""
    out = {ns: dict(d) for ns, d in selection.items()}
    for ns, key in documents:
        out.setdefault(ns, {})[key] = []
    return out


def _carried_pages(answer: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The added rows a saved answer listed, as pages to add again: documents by
    namespace, memory ids with theirs."""
    documents: dict[str, list[str]] = {}
    memories: dict[str, list[str]] = {}
    for r in answer.get("added_rows") or []:
        kind = documents if r.get("kind") == "document" else memories
        kind.setdefault(str(r.get("namespace")), []).append(str(r.get("key")))
    return added_pages(documents, memories)


def _added_keys(pages: Sequence[Mapping[str, Any]]) -> tuple[set[tuple[str, str]], set[str]]:
    """(namespace, address) of each added document, and each added memory id: one id
    names one memory whatever namespace a token gives it, which the answer then lists
    under the namespace that holds it."""
    documents: set[tuple[str, str]] = set()
    memories: set[str] = set()
    for p in pages:
        ns = str(p.get("namespace") or "")
        documents.update((ns, str(a)) for a in p.get("documents") or [])
        memories.update(str(m) for m in p.get("memories") or [])
    return documents, memories


def _answered(answer: Mapping[str, Any]) -> set[str]:
    """The namespaces an answer searched: each of its blocks'."""
    return {str(b.get("namespace")) for b in answer.get("namespaces") or []}


def _covered_skips(
    tokens: Sequence[str], body: Mapping[str, Any], answer: Mapping[str, Any]
) -> list[tuple[str, str]]:
    """The documents of `tokens` that the answer adds as covered by its selection, in a
    namespace it searched, while the selection sent keeps them: a leave-out of such an
    added row alone changes nothing."""
    covered = {
        (str(r.get("namespace")), str(r.get("key")))
        for r in answer.get("added_rows") or []
        if r.get("kind") == "document" and r.get("label") == "covered_by_selection"
    }
    searched, selection = _answered(answer), body.get("selection") or {}
    return [
        (ns, key)
        for ns, key in map(_skip, tokens)
        if (ns, key) in covered and ns in searched and key not in selection.get(ns, {})
    ]


# ============================================================
# The answer as lines
# ============================================================


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _day(value: object) -> str:
    return str(value)[:10] if value else "no date"


def _quoted(names: Sequence[str]) -> str:
    return ", ".join(f'"{_escaped(n)}"' for n in names)


def _doc_line(ns: str, d: Mapping[str, Any]) -> str:
    """One document: basis, state, turns, names, title and day, then NS/ADDRESS."""
    fields = [_BASIS.get(str(d.get("match_basis")), str(d.get("match_basis")))]
    if d.get("deleted"):
        fields.append(f"deleted {_day(d.get('deleted_at'))}, still restorable")
    if d.get("on_hold"):
        fields.append(f"on legal hold {', '.join(map(str, d.get('hold_ids') or []))}")
    if not d.get("selected_names") and d.get("matched_names"):
        fields.append("skipped")
    elif d.get("participant_only"):
        fields.append("participant only")
    else:
        fields.append(_plural(int(d.get("turns") or 0), "turn", "turns"))
    fields.append(f"as {_quoted(d.get('matched_names') or [])}")
    fields.append(f"{_escaped(d.get('title') or 'Untitled')} · {_day(d.get('item_time'))}")
    fields.append(_escaped(f"{ns}/{d.get('source_uri')}"))
    return _SEP.join(fields)


def _group(d: Mapping[str, Any]) -> int:
    """Name-only matches first (they may be other people), then deleted, then held."""
    if d.get("match_basis") == "name_only":
        return 0
    if d.get("deleted"):
        return 1
    return 2 if d.get("on_hold") else 3


def ordered_documents(answer: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    docs = [
        (str(b.get("namespace")), d)
        for b in answer.get("namespaces") or []
        for d in b.get("documents") or []
    ]
    docs.sort(key=lambda nd: (nd[0], nd[1].get("source_uri") or ""))
    docs.sort(key=lambda nd: str(nd[1].get("item_time") or ""), reverse=True)
    docs.sort(key=lambda nd: (_group(nd[1]), nd[0]))
    return docs


def _noun(docs: Sequence[Mapping[str, Any]], n: int) -> str:
    """The word for these documents: their kind when they share one, else documents."""
    kinds = {str(d.get("item_type")) for d in docs}
    shared = kinds.pop() if len(kinds) == 1 else ""
    one, many = _ITEM_NOUNS.get(shared, ("document", "documents"))
    return one if n == 1 else many


def _summary(block: Mapping[str, Any], fate: str) -> list[str]:
    ns = _line(block.get("namespace"))
    docs = block.get("documents") or []
    by: dict[str, int] = {}
    for d in docs:
        by[str(d.get("match_basis"))] = by.get(str(d.get("match_basis")), 0) + 1
    how = ", ".join(f"{n} by {_BASIS[k]}" for k, n in by.items() if k in _BASIS)
    turns = sum(int(d.get("turns") or 0) for d in docs)
    found = _plural(len(docs), "document", "documents")
    parts = [f"{ns}: {found} ({how}), {_plural(turns, 'turn', 'turns')}"]
    listed = block.get("decisions_quoting") or []
    quoting = [q for q in listed if not q.get("scrub_only") and not q.get("kept")]
    stays = sum(1 for q in listed if q.get("scrub_only"))
    if quoting:
        kept = sum(1 for q in quoting if q.get("frozen"))
        tail = f" ({kept} kept by a person)" if kept else ""
        parts.append(
            f"{_plural(len(quoting), 'decision quotes', 'decisions quote')} the person{tail}"
        )
    if stays:
        parts.append(
            f"{_plural(stays, 'decision stays', 'decisions stay')} (the person's words are "
            "removed from earlier versions and pending proposals)"
        )
    # Another writer's decision whose current version quotes the person stays as written.
    if as_written := len(listed) - len(quoting) - stays:
        stay = _plural(
            as_written, "decision recorded directly stays", "decisions recorded directly stay"
        )
        parts.append(
            f"{stay} as written (the current version still quotes the person, whose words "
            "are removed only from earlier versions and pending proposals)"
        )
    naming = block.get("decisions_naming") or []
    if naming:
        linked = sum(1 for d in naming if d.get("by_field"))
        always = sum(1 for d in naming if d.get("kept"))
        # A decision another writer holds is kept whatever the naming option asks.
        direct = "recorded directly and kept whatever is asked"
        kept_how = direct if always == len(naming) else "kept unless asked to delete them too"
        notes = (
            f", {linked:,} unlinked from the person as owner or decision maker" if linked else ""
        )
        notes += f", {always:,} {direct}" if 0 < always < len(naming) else ""
        parts.append(
            f"{_plural(len(naming), 'decision names', 'decisions name')} the person without "
            f"quoting them ({kept_how}, the person's words removed from earlier versions and "
            f"pending proposals{notes})"
        )
    if mentions := int(block.get("mentions") or 0):
        parts.append(
            f"{_plural(mentions, 'mention', 'mentions')} by other speakers stay (never erased)"
        )
    if held := block.get("held") or []:
        ids = sorted({h for x in held for h in x.get("hold_ids") or []})
        parts.append(f"{len(held)} on legal hold ({', '.join(ids)})")
    lines = ["; ".join(parts)]
    if gone := [d for d in docs if d.get("deleted")]:
        lines.append(
            f"{ns}: {len(gone):,} deleted {_noun(gone, len(gone))} still restorable "
            "(erasing removes them for good)"
        )
    if more := int(block.get("documents_more") or 0):
        lines.append(
            f"{ns}: {_plural(more, 'more document matches', 'more documents match')} than Loom "
            "lists (1,000 per namespace). Erasing also removes this person's turns from the "
            "documents past the list that match by email or Slack ID, never from name-only ones."
        )
    if outside := int(block.get("decisions_outside_scope") or 0):
        lines.append(_decisions_outside(outside, fate))
    if unlisted := int(block.get("decisions_more") or 0):
        what = _plural(unlisted, "more decision quotes or names", "more decisions quote or name")
        them = "it" if unlisted == 1 else "them"
        lines.append(
            f"{ns}: {what} this person than Loom lists (past the 500 of each list, or where "
            f"you cannot read {them}); an erasure judges {them} as it does the listed ones."
        )
    return lines


def _outside_fate(answer: Mapping[str, Any]) -> str:
    """What a confirmation of the preview does with the decisions and derived rows
    counted outside the caller's reach: `org`, an org-wide admin's reaches them;
    `recorded`, a namespace admin's leaves those outside its namespaces and records each
    it would erase; `older`, an answer from a server a release behind, which records
    none."""
    reach = answer.get("decisions_reach")
    if reach == "org":
        return "org"
    return "recorded" if reach == "scope" and answer.get("outside_line") else "older"


def _decisions_outside(n: int, fate: str) -> str:
    """The line on `n` decisions in namespaces the caller doesn't administer."""
    them = "it" if n == 1 else "them"
    head = (
        f"{_plural(n, 'decision that quotes', 'decisions that quote')} or "
        f"{'names' if n == 1 else 'name'} this person {'is' if n == 1 else 'are'} "
        "in namespaces you don't administer"
    )
    if fate == "org":
        return f"{head}: as an org-wide admin, this erasure reaches {them} too."
    if fate == "recorded":
        return (
            f"{head}: this erasure leaves {them} and records each it would erase for a later "
            "preview."
        )
    return f"{head}: only an org admin's erasure can change {them}."


def _derived_outside(n: int, fate: str) -> str:
    """The line on `n` derived records the caller can't list: in namespaces it doesn't
    administer, or shadow rows whose label holds a namespace it can't read."""
    them = "it" if n == 1 else "them"
    head = (
        f"{_plural(n, 'derived record that quotes', 'derived records that quote')} or "
        f"{'names' if n == 1 else 'name'} this person {'is' if n == 1 else 'are'}"
    )
    if fate == "org":
        return (
            f"{head} where you can't list {them}: as an org-wide admin, this erasure reaches "
            f"{them} too."
        )
    if fate == "recorded":
        return (
            f"{head} where you can't list {them}: this erasure reaches any in its own "
            "namespaces and leaves the rest, recording each it would erase for a later preview."
        )
    return (
        f"{head} in namespaces this erasure does not reach: only an org admin's erasure can "
        f"change {them}."
    )


def _suggestion_text(s: Mapping[str, Any]) -> str:
    where = ", ".join(
        f"{_plural(int(src.get('items') or 0), 'document', 'documents')} of "
        f"{_escaped(src.get('name') or 'uploads')}"
        for src in s.get("sources") or []
    )
    return f'"{_escaped(s.get("label"))}" ({where})'


def _title_line(ns: str, t: Mapping[str, Any]) -> str:
    if t.get("can_retitle"):
        cite = int(t.get("decisions_citing") or 0)
        what = "would be retitled" + (
            f" · {_plural(cite, 'other decision cites', 'other decisions cite')} it" if cite else ""
        )
    else:
        what = "kept: Slack owns the channel name"
    return _SEP.join(
        [_escaped(f"{ns}/{t.get('source_uri')}"), f'"{_escaped(t.get("title"))}"', what]
    )


def _capped(lines: list[str], limit: int, noun: str) -> list[str]:
    if len(lines) <= limit:
        return lines
    return [*lines[:limit], f"  {len(lines) - limit:,} more {noun}; see --json"]


# Why a namespace goes unchecked, the causes `unchecked_namespaces` covers, and what to do
# about those that previewing it again at once does not change.
_UNCHECKED_WHY = (
    "A namespace goes unchecked when the preview ran out of time, past the first 500 "
    "namespaces, past the first 200 mirrors whose copies it counts, when its chats store "
    "more than 100 Slack member ids beside the emails, when more than 100 of its accounts "
    "hold one of the emails (a shared address), when more than 1,000 of its documents wait "
    "for delivery to ClickHouse, or when the Slack member ids or other accounts found for the "
    "emails there, with those of the namespaces checked before it, would number more than 20 "
    "of a kind, the most one erasure takes. Documents waiting for delivery land in a moment: "
    "preview again then. One still unchecked when previewed alone holds more ids for the "
    "emails than one erasure takes, or shares an email among more than 100 accounts: preview "
    "it by --slack-user-id, --upstream-id or --speaker-name without --email, which leaves out "
    "what matches only by the email."
)


def _unchecked_lines(answer: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    left = [str(n) for n in answer.get("unchecked_namespaces") or []]
    if left:
        shown = ", ".join(_line(n) for n in left[:5]) + (", ..." if len(left) > 5 else "")
        out.append(
            f"Not checked: {_plural(len(left), 'namespace', 'namespaces')} ({shown}). Preview "
            "them with --unchecked-from and the file --save wrote, 500 at a time; a saved "
            f"preview names only the namespaces checked here. {_UNCHECKED_WHY}"
        )
    for block in answer.get("namespaces") or []:
        out += [f"Not checked: {_line(u.get('hint'))}" for u in block.get("unchecked") or []]
    return out


def render(answer: Mapping[str, Any], *, limit: int) -> list[str]:
    """The answer as a person reads it: what could not be checked first, then each
    namespace's summary, one line per document and per title, and the changes."""
    blocks = list(answer.get("namespaces") or [])
    lines = _unchecked_lines(answer)
    lines += _resolved_lines(blocks)
    lines += _capped(_account_lines(blocks), limit, "accounts")
    if any(
        m.get("kind") == CHAT_KIND and m.get("step") != "supplied"
        for b in blocks
        for m in b.get("matched_ids") or []
    ):
        lines.append(
            "A Slack member id found from the email that is not this person's: preview again "
            "with --from-preview and --leave-out-slack-user-id ID, and the erasure leaves it "
            "out."
        )
    suggestions = [_suggestion_text(s) for b in blocks for s in b.get("name_suggestions") or []]
    if suggestions:
        lines.append(f"Names this person may appear under: {', '.join(suggestions)}")
    if forms := answer.get("search_forms") or []:
        lines.append(f"Forms a text may name them by: {', '.join(_escaped(f) for f in forms)}")
    docs = ordered_documents(answer)
    if not docs and not any(b.get("code_rows") for b in blocks):
        lines.append(_no_match(blocks))
    fate = _outside_fate(answer)
    for b in blocks:
        if b.get("documents"):
            lines += _summary(b, fate)
    if docs:
        lines.append(
            "Documents (name-only matches first: they can be other people with the same name; "
            "leave one out with --skip-document NS/ADDRESS):"
        )
        lines += _capped([f"  {_doc_line(ns, d)}" for ns, d in docs], limit, "documents")
    titles = [
        f"  {_title_line(str(b.get('namespace')), t)}"
        for b in blocks
        for t in b.get("titles_naming") or []
    ]
    if titles:
        lines.append(
            "Titles naming the person (an erasure would retitle them; Slack keeps its "
            "channel names):"
        )
        lines += _capped(titles, limit, "titles")
    for b in blocks:
        lines += _code_lines(b, limit)
        lines += [_mirror_line(b, m) for m in b.get("mirrors") or []]
    for b in blocks:
        lines += _derived_lines(b, limit, fate)
    if derived_line := answer.get("derived_line"):
        lines.append(_line(derived_line))
    lines += _outside_lines(answer, limit)
    lines += _added_lines(answer, limit)
    changes = [c for b in blocks for c in b.get("changes") or []]
    if changes:
        lines.append(f"Changes since the earlier preview: {'; '.join(_line(c) for c in changes)}")
    if forms:
        lines.append("Search for rows this preview cannot find:")
        lines += search_commands(forms).rstrip("\n").split("\n")
    return lines


def _token(row: Mapping[str, Any]) -> str:
    """NS/KEY of an added row, or KEY alone for a memory id no namespace answered."""
    ns, key = str(row.get("namespace") or ""), str(row.get("key") or "")
    return f"{ns}/{key}" if ns else key


# How a line of a repository's kept head writes the person, as the dashboard words it.
_FORM_WORDS: Final[Mapping[str, str]] = {
    "identifier": "identifier",
    "display_name": "display name",
    "name": "name",
}


def _added_line(x: Mapping[str, Any], *, kind: bool) -> str:
    """An added row's matched line; with `kind` (a repository's kept head, whose file is
    edited by hand) how it writes the person."""
    how = f" ({_FORM_WORDS.get(str(x.get('kind')), _line(x.get('kind')))})" if kind else ""
    return f"line {int(x.get('line') or 0)}{how}: {_escaped(x.get('text'))}"


def _added_lines(answer: Mapping[str, Any], limit: int) -> list[str]:
    """The rows added from the identifier search, each with what the erasure does with it
    and the lines that name the person now, then the keys it did not add and why."""
    rows = answer.get("added_rows") or []
    out: list[str] = []
    if rows:
        out.append(
            f"Rows added from the identifier search ({int(answer.get('added_rows_total') or 0):,}; "
            "leave one out with --skip-document NS/KEY):"
        )
    listed: list[str] = []
    for r in rows:
        token = _escaped(_token(r))
        fields = [str(r.get("words") or r.get("label"))]
        if r.get("held"):
            fields.append("on legal hold: erased when the hold is released")
        listed.append(f"  {_SEP.join([*fields, token])}")
        kept = r.get("label") == "head_kept"
        listed += [f"    {_added_line(x, kind=kept)}" for x in r.get("lines") or []]
        if gone := r.get("gone_line"):
            listed.append(f"    {gone}")
        if r.get("not_searched") and answer.get("not_searched_line"):
            listed.append(f"    {answer['not_searched_line']}")
        if r.get("label") == "head_kept" and answer.get("follow_up_line"):
            listed.append(f"    {answer['follow_up_line']}")
    out += _capped(listed, limit, "added row lines")
    unrecorded = [
        f"  {_escaped(_token(u))}: {_line(u.get('words'))}"
        for u in answer.get("added_unrecorded") or []
    ]
    if unrecorded:
        out.append("Not added:")
        out += _capped(unrecorded, limit, "keys")
    return out


def _derived_lines(block: Mapping[str, Any], limit: int, fate: str) -> list[str]:
    """The block's rows built from the person's items that quote or name them, each with
    its kind, address, basis and link, then those in the erasure's reach it does not list
    and those outside its reach, counted."""
    ns = _line(block.get("namespace"))
    rows = block.get("derived_rows") or []
    lines: list[str] = []
    if rows:
        kinds = [str(r.get("kind")) for r in rows]
        by_kind = ", ".join(
            _plural(kinds.count(k), *nouns) for k, nouns in DERIVED_NOUNS.items() if k in kinds
        )
        lines.append(f"{ns}: derived records built from this person's items ({by_kind}):")
        listed = [
            "  "
            + " · ".join(
                [
                    DERIVED_NOUNS.get(str(r.get("kind")), (str(r.get("kind")), ""))[0],
                    f"{_line(r.get('namespace'))}/{_escaped(r.get('key'))}",
                    "quotes them" if r.get("basis") == "quotes" else "names them",
                    _escaped(r.get("path")),
                    _escaped(r.get("summary")),
                ]
            )
            for r in rows
        ]
        lines += _capped(listed, limit, "derived records")
    if more := int(block.get("derived_more") or 0):
        what = _plural(
            more, "more derived record quotes or names", "more derived records quote or name"
        )
        them = "it" if more == 1 else "them"
        lines.append(
            f"{ns}: {what} this person than Loom lists (past the 500 of each kind, or where "
            f"you cannot read {them}); an erasure judges {them} too."
        )
    if outside := int(block.get("derived_outside_scope") or 0):
        lines.append(_derived_outside(outside, fate))
    return lines


# A row left outside, named as the dashboard names it: derived rows marked derived, as no
# heading tells them from a source document beside the decisions.
_OUTSIDE_NOUNS: Final = {
    "decision": "decision",
    "document": "derived document",
    "memory": "derived memory",
    "shadow": "shadow row",
}


def _outside_identity(row: Mapping[str, Any]) -> list[str]:
    """A listed row's agent, user and session, each that is set: what tells two memories
    of one key in a namespace apart."""
    return [
        f"{label} {_escaped(row.get(field))}"
        for label, field in (("agent", "agent"), ("user", "user_id"), ("session", "session_id"))
        if row.get(field) not in (None, "", "-")
    ]


def _outside_lines(answer: Mapping[str, Any], limit: int) -> list[str]:
    """The rows earlier erasures of the person left outside their reach, listed where the
    caller administers and counted elsewhere, then who erases such a copy: the answer's
    line, shown whenever a row is left outside."""
    rows = answer.get("outside_rows") or []
    more = int(answer.get("outside_rows_more") or 0)
    lines: list[str] = []
    if rows:
        lines.append("Left outside the reach of earlier erasures (this erasure judges them):")
        listed = [
            "  "
            + " · ".join(
                [
                    _OUTSIDE_NOUNS.get(str(r.get("kind")), str(r.get("kind"))),
                    f"{_line(r.get('namespace'))}/{_escaped(r.get('key'))}",
                    *_outside_identity(r),
                    "quoted them" if r.get("basis") == "quotes" else "named them",
                ]
            )
            for r in rows
        ]
        lines += _capped(listed, limit, "records left outside")
    if more:
        lines.append(
            f"{_plural(more, 'more record', 'more records')} left outside the reach of earlier "
            f"erasures, where you can't list {'it' if more == 1 else 'them'} or past the 500 "
            "listed."
        )
    blocks = answer.get("namespaces") or []
    outside = (
        rows
        or more
        or any(
            int(b.get("decisions_outside_scope") or 0) or int(b.get("derived_outside_scope") or 0)
            for b in blocks
        )
    )
    if outside and (line := answer.get("outside_line")):
        lines.append(_line(line))
    return lines


def _resolved_lines(blocks: Sequence[Mapping[str, Any]]) -> list[str]:
    """Each workspace's lookup of an email once: every block the chat member ids key
    repeats it. A line with no workspace holds ids only a stored chat holds beside the
    email or on a participant whose stored identity holds its person key, which the
    account lines show with how they were found."""
    out: list[str] = []
    for b in blocks:
        for r in b.get("resolved") or []:
            if not r.get("workspace"):
                continue
            line = (
                f"Resolved: {_escaped(r.get('email'))} -> "
                f"{', '.join(_escaped(m) for m in r.get('member_ids') or [])} "
                f"({_escaped(r.get('workspace'))})"
            )
            if line not in out:
                out.append(line)
    return out


def _account_lines(blocks: Sequence[Mapping[str, Any]]) -> list[str]:
    """Each matched account once, in clear, with how it was found, the names it shows and
    the namespaces that answered it: every block its documents may key answers a chat
    member id, so the blocks repeat it."""
    accounts: dict[tuple[str, str], dict[str, Any]] = {}
    for b in blocks:
        for m in b.get("matched_ids") or []:
            seen = accounts.setdefault(
                (str(m.get("kind")), str(m.get("id"))),
                {"step": m.get("step"), "shown": [], "current": "", "unnamed": False, "in": []},
            )
            seen["in"].append(str(b.get("namespace")))
            seen["shown"] += [n for n in m.get("display_names") or [] if n not in seen["shown"]]
            seen["current"] = seen["current"] or m.get("current_name") or ""
            seen["unnamed"] = seen["unnamed"] or bool(m.get("no_display_name"))
    out: list[str] = []
    for (kind, ident), a in accounts.items():
        fields = [
            f"Matched: {_escaped(kind)} {_escaped(ident)}",
            _STEPS.get(str(a["step"]), str(a["step"])),
        ]
        if a["shown"]:
            fields.append(f"as {_quoted(sorted(a['shown']))}")
        if a["current"]:
            fields.append(f'now "{_escaped(a["current"])}"')
        elif a["unnamed"] and not a["shown"]:
            fields.append(_NO_DISPLAY_NAME)
        fields.append(f"in {_namespaces_text(a['in'])}")
        out.append(_SEP.join(fields))
    return out


def _namespaces_text(names: Sequence[str]) -> str:
    shown = ", ".join(_line(n) for n in names[:5])
    if len(names) <= 5:
        return shown
    return f"{_plural(len(names), 'namespace', 'namespaces')} ({shown}, ...)"


def _code_lines(block: Mapping[str, Any], limit: int) -> list[str]:
    """A repository's change-history rows by the person's login, newest first."""
    rows = block.get("code_rows") or []
    if not rows:
        return []
    more = int(block.get("code_rows_more") or 0)
    total = _plural(len(rows) + more, "change-history row", "change-history rows")
    head = (
        f"{_line(block.get('namespace'))}: {total} by the person's login in "
        f"{_escaped(rows[0].get('repository'))}"
    )
    lines = [head + (f" ({more:,} past the 1,000 listed)" if more else "") + ":"]
    listed = [
        f"  {_ROW_KINDS.get(str(r.get('row_kind')), str(r.get('row_kind')))} "
        f"#{int(r.get('number') or 0)} · {_day(r.get('time'))}"
        for r in rows
    ]
    return lines + _capped(listed, limit, "rows")


def mirror_sources(m: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """A mirror line's sources, escaped: those whose per-item copies it keeps, and those no
    longer mirrored, whose copies the switch is retiring."""
    retiring = set(m.get("retiring") or [])
    names = m.get("sources") or []
    return (
        [_escaped(n) for n in names if n not in retiring],
        [_escaped(n) for n in names if n in retiring],
    )


def _mirror_line(block: Mapping[str, Any], m: Mapping[str, Any]) -> str:
    kept, retiring = mirror_sources(m)
    count, derived = m.get("count"), m.get("derived")
    figures = [] if count is None else [f"{_plural(int(count), 'document', 'documents')} of theirs"]
    if derived is not None:
        figures.append(_plural(int(derived), "derived row", "derived rows"))
    there = f" ({', '.join(figures)})" if figures else ""
    said: list[str] = []
    if kept:
        said.append(
            f"keeps per-item copies of {', '.join(kept)}: a person erasure erases the "
            "person's words there too, unless erase leaves the mirror (--leave-mirror)."
        )
    if retiring:
        which = "which is" if len(retiring) == 1 else "which are"
        said.append(
            f"{'It also holds' if kept else 'holds'} copies of {', '.join(retiring)}, {which} "
            "no longer mirrored: they are being retired by the switch and need no action."
        )
    head = f"{_line(block.get('namespace'))}: mirror {_escaped(m.get('code'))}{there}"
    return f"{head} {' '.join(said)}"


def _no_match(blocks: Sequence[Mapping[str, Any]]) -> str:
    counted = sum(int(u.get("documents") or 0) for b in blocks for u in b.get("unchecked") or [])
    tail = (
        f" {_plural(counted, 'document', 'documents')} could not be checked (above)."
        if counted
        else ""
    )
    return f"No match by these identifiers in the documents Loom could check.{tail}"


# ============================================================
# Save and run
# ============================================================


def saved_request(body: Mapping[str, Any], answer: Mapping[str, Any]) -> dict[str, Any]:
    """What a saved preview keeps of the request: the namespaces checked (never one left
    unsearched), the identifiers, and the documents the answer left out. A document the
    selection does not name erases every name matched in it, so a name added later is
    selected wherever it matches."""
    blocks = answer.get("namespaces") or []
    selection: dict[str, dict[str, list[str]]] = {}
    for b in blocks:
        for d in b.get("documents") or []:
            if d.get("matched_names") and not d.get("selected_names"):
                selection.setdefault(str(b.get("namespace")), {})[d["source_uri"]] = []
    return {
        "org": body.get("org", ""),
        "namespaces": [str(b.get("namespace")) for b in blocks],
        "identifiers": body.get("identifiers") or {},
        "selection": selection,
        **({"added_left_out": list(left)} if (left := body.get("added_left_out")) else {}),
    }


def save(
    path: str, *, server: str, org: str, body: Mapping[str, Any], answer: Mapping[str, Any]
) -> None:
    """Write the preview file, readable by its owner only: it holds the person's
    identifiers in clear."""
    data = {
        "v": SAVE_VERSION,
        "server": server,
        "org": org,
        "request": saved_request(body, answer),
        "answer": answer,
    }
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        # os.open sets the mode only on a file it creates: an older file is narrowed
        # before it holds anything (os.chmod: Windows has no os.fchmod before 3.13).
        os.chmod(path, 0o600)
        json.dump(data, f, indent=2, default=str)


async def _call(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> tuple[Any, str, str]:
    """The answer, the server's address and the org the call ran as."""
    from loom.erasure import ErasureClient

    first = body["namespaces"][0]
    session = argparse.Namespace(**{**vars(args), "namespace": "" if first == "*" else first})
    async with _session(session, base_url) as agent:
        ids = body["identifiers"]
        client = ErasureClient(agent)
        identifiers = {
            "namespaces": body["namespaces"],
            "emails": ids.get("emails") or [],
            "slack_user_ids": ids.get("slack_user_ids") or [],
            "speaker_names": ids.get("speaker_names") or [],
            "upstream_ids": ids.get("upstream_ids") or [],
            "left_out_slack_user_ids": ids.get("left_out_slack_user_ids") or [],
        }
        pages = list(body.get("added_rows") or [])
        answer = _applied(
            await client.speaker_preview(
                **identifiers,
                selection=body.get("selection") or None,
                earlier=body.get("earlier") or None,
                earlier_revisions=body.get("earlier_revisions") or None,
                added_rows=pages[:MAX_ADDED_PAGES],
            ),
            ["added_rows"] if pages else [],
        )
        if pages or answer.get("added_next"):
            answer = await _added_answer(client, identifiers, answer, pages[MAX_ADDED_PAGES:])
        return answer, server_shown(agent.transport.base_url), agent.org


def listed_left_out(left_out: Sequence[str], answer: Mapping[str, Any]) -> list[str]:
    """The added rows' leave-outs that name a row the answer adds, every page of it: a
    row the new preview did not add again (gone, or no longer naming the person) loses
    its leave-out, as on the dashboard, so the saved request names no row the server
    would refuse as one the preview did not add."""
    added = {_token(r) for r in answer.get("added_rows") or []}
    return [t for t in left_out if t in added]


def _unlisted(token: str, answer: Mapping[str, Any]) -> str:
    """Why a --skip-document token names no row the answer adds, with the rows it adds
    under the same key: a memory id is listed under the namespace that holds it, whatever
    namespace the token gave."""
    key = token.partition("/")[2]
    same = [_token(r) for r in answer.get("added_rows") or [] if str(r.get("key")) == key]
    hint = f"; it added {', '.join(same)}" if same else ""
    return _escaped(f"--skip-document {token} names no row this preview added{hint}")


def _applied(answer: dict[str, Any], sent: Sequence[str]) -> dict[str, Any]:
    """`answer`, or NotAppliedError when it names a field of `sent` in `ignored_args`: a
    server a release behind previews afresh, taking no added row and adding to no
    record."""
    if missed := cli_output.unapplied(answer, sent):
        raise NotAppliedError("", fields=tuple(missed))
    return answer


async def _added_answer(
    client: ErasureClient,
    identifiers: Mapping[str, Any],
    answer: dict[str, Any],
    rest: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The answer with the rest of the added pages sent to its record, MAX_ADDED_PAGES a
    call, then every page of its added rows listed: the hash of the call that added the
    last pages covers them all (a call that only lists a page answers none), and every
    call's `degraded` and `ignored_args` are kept for `print_notes`. NotAppliedError when
    a call to the record comes back as a fresh preview."""
    preview_id = str(answer.get("preview_id") or "")
    unrecorded = list(answer.get("added_unrecorded") or [])
    last = answer
    calls = [last]
    for i in range(0, len(rest), MAX_ADDED_PAGES):
        last = _applied(
            await client.speaker_preview(
                **identifiers, preview_id=preview_id, added_rows=rest[i : i + MAX_ADDED_PAGES]
            ),
            ["preview_id", "added_rows"],
        )
        calls.append(last)
        unrecorded += last.get("added_unrecorded") or []
    sha256 = last.get("preview_sha256", answer.get("preview_sha256"))
    rows = list(last.get("added_rows") or [])
    while nxt := last.get("added_next"):
        cursor = str((nxt.get("arguments") or {}).get("added_cursor") or "")
        last = _applied(
            await client.speaker_preview(**identifiers, preview_id=preview_id, added_cursor=cursor),
            ["preview_id", "added_cursor"],
        )
        calls.append(last)
        rows += last.get("added_rows") or []
    notes = {
        key: list(dict.fromkeys(str(n) for call in calls for n in call.get(key) or []))
        for key in ("degraded", "ignored_args")
    }
    return {
        **answer,
        **{key: entries for key, entries in notes.items() if entries},
        "preview_sha256": sha256,
        "added_rows": rows,
        "added_rows_total": last.get("added_rows_total", len(rows)),
        "added_next": None,
        "added_unrecorded": unrecorded,
    }


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom erasure`; a refusal prints `loom erasure: <code>: <message>` and exits 1."""
    if args.erasure_cmd == "request":
        return cli_erasure_saga.run_request(args, base_url)
    if args.erasure_cmd == "export":
        return cli_erasure_export.run_export(args, base_url)
    if args.erasure_cmd == "status":
        return cli_erasure_saga.run_status(args, base_url)
    if args.erasure_cmd == "list":
        return cli_erasure_saga.run_list(args, base_url)
    if args.erasure_cmd == "suppressions":
        return cli_erasure_suppressions.run(args, base_url)
    if args.speaker_cmd == "erase":
        return cli_erasure_saga.run_erase(args, base_url)
    if args.speaker_cmd == "export":
        return cli_erasure_export.run_speaker_export(args, base_url)
    try:
        body = build_request(args)
    except (OSError, ValueError) as e:
        print(f"loom erasure: {_line(e)}", file=sys.stderr)
        return 2
    try:
        answer, server, org = asyncio.run(_call(args, base_url, body))
        if covered := _covered_skips(args.skip_document, body, answer):
            # Under ["*"] an answer is what shows the namespaces searched: the preview runs
            # again with each document a token leaves out that it covers left out of its
            # selection too.
            body = {**body, "selection": _unselected(body["selection"], covered)}
            answer, server, org = asyncio.run(_call(args, base_url, body))
    except NotAppliedError as e:
        cli_output.report("erasure", e, args)
        return 1
    except LoomError as e:
        message = str(e.detail.get("message") or e)
        print(f"loom erasure: {e.code}: {_line(message)}", file=sys.stderr)
        return 1
    if left_out := body.get("added_left_out"):
        listed = listed_left_out(left_out, answer)
        # A leave-out typed now that names neither an added row nor a document the
        # selection leaves out would leave the row in unseen; one carried from
        # --from-preview whose row is no longer added goes quietly.
        reached = set(listed).union(
            f"{b.get('namespace')}/{d.get('source_uri')}"
            for b in answer.get("namespaces") or []
            for d in b.get("documents") or []
        )
        if unlisted := [t for t in args.skip_document if t in left_out and t not in reached]:
            for token in unlisted:
                print(f"loom erasure: {_unlisted(token, answer)}", file=sys.stderr)
            return 2
        body = {**body, "added_left_out": listed}
    if rest := body.get("unchecked_rest"):
        # The namespaces this preview did not reach yet, after those it ran out of time for.
        left = [str(ns) for ns in answer.get("unchecked_namespaces") or []]
        answer = {**answer, "unchecked_namespaces": _added(left, rest)}
    if notes := body.get("carried_notes"):
        answer = {**answer, "degraded": _added(list(answer.get("degraded") or []), notes)}
    if args.save:
        save(args.save, server=server, org=org, body={**body, "org": org}, answer=answer)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    lines = render(answer, limit=args.limit)
    if args.save:
        lines += _saved_lines(args, answer)
    print("\n".join(lines))
    cli_output.print_notes(answer)
    return 0


def _saved_lines(args: argparse.Namespace, answer: Mapping[str, Any]) -> list[str]:
    out = [
        f"Saved preview {_escaped(args.save)} (sha256 {answer.get('preview_sha256')}). The file "
        "holds the person's identifiers in clear; delete it when you are done."
    ]
    first = next(
        (s for b in answer.get("namespaces") or [] for s in b.get("name_suggestions") or []), None
    )
    if first:
        words = ["loom", "erasure", "speaker", "preview", "--from-preview", args.save]
        words += [
            *cli_output.option("--speaker-name", str(first.get("label"))),
            "--save",
            args.save,
        ]
        command = cli_output.printed_command(words, cli_output.session_words(args))
        out.append(f"Add a suggested name with: {command}")
    return out


__all__ = [
    "add_parser",
    "build_request",
    "mirror_sources",
    "ordered_documents",
    "render",
    "run",
    "save",
    "saved_request",
]
