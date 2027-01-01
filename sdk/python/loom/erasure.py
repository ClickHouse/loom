"""Erasure client. Scoped deletion across all configured backends.

# Erase what is filed under one user id, across all namespaces in the org
result = await admin.erasure.request_user_id(
    "alice@example.com", requester="ops@example.com",
)
assert result["status"] == "completed"
# What the person wrote under their own account is filed under another user id and stays
left = result["memories_written_left"]  # [{"namespace": "team-x", "memories": 2}]

# Erase one person's words and items across sources: preview, then erase what it answered
ids = {"emails": ["ana@acme.com"], "slack_user_ids": [], "speaker_names": []}
answer = await admin.erasure.speaker_preview(namespaces=["eng"], emails=ids["emails"])
started = await admin.erasure.request_speaker_from_preview(
    {"request": {"identifiers": ids}, "answer": answer}, requester="dana@acme.com",
)
"""

from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from loom._not_applied import not_applied, not_applied_error
from loom.errors import LoomError, NotAppliedError

if TYPE_CHECKING:
    from loom.agent import Agent

_IDENTIFIER_KEYS = ("emails", "slack_user_ids", "speaker_names")
CHAT_KIND = "slack"  # a matched id of this kind is a chat member id the erasure keys
_NO_IDENTIFIER = "this preview names the person by no identifier an erasure takes"


# The keys of one kind one page of `erasure.speaker_preview`'s `added_rows` names, and the
# pages one call carries.
ADDED_PAGE_KEYS = 500
MAX_ADDED_PAGES = 20
_NO_ANSWERS = "This file holds no search answers; run the identifier search and add its file."
_NOT_AN_ANSWER = (
    "Item {n} of this file is not a knowledge.grep or memory.list answer; add the file the "
    "search wrote, unchanged."
)
_JSON_SPACE = " \t\n\r"  # what JSON allows between values, as the dashboard skips it


def added_pages(
    documents: Mapping[str, Sequence[str]], memories: Mapping[str, Sequence[str]]
) -> list[dict[str, Any]]:
    """Keys as `added_rows` pages, ADDED_PAGE_KEYS of a kind a page, in the order given:
    the documents of each namespace, then the memory ids of each, those under '' in pages
    with no namespace, which the server resolves."""
    k = ADDED_PAGE_KEYS
    pages = [
        {"namespace": ns, "documents": list(uris[i : i + k])}
        for ns, uris in documents.items()
        for i in range(0, len(uris), k)
    ]
    return pages + [
        {**({"namespace": ns} if ns else {}), "memories": list(ids[i : i + k])}
        for ns, ids in memories.items()
        for i in range(0, len(ids), k)
    ]


def _refuse_constant(name: str) -> Any:
    """`NaN`, `Infinity` and `-Infinity` are no JSON: the dashboard's parser refuses them,
    and so does this one."""
    raise ValueError(f"not JSON: {name}")


def _key(value: Any, n: int) -> str:
    """A namespace, address or memory id of item `n`: '' for null or a missing one, which
    is skipped; ValueError for any value that is no string, which no answer writes."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(_NOT_AN_ANSWER.format(n=n))
    return value


def parse_added_text(text: str) -> list[dict[str, Any]]:
    """The `added_rows` pages of an identifier search's file: the `knowledge.grep` and
    `memory.list` answers it holds, concatenated as `loom call` printed them (each one
    pretty-printed or on one line, JSON whitespace between them). A grep answer's lines
    give each document by (namespace, source_uri); a memory.list answer's entries give
    each memory id, in pages with no namespace, which the server resolves. Every other
    field, a line or entry that is no object, and a null or missing key are ignored, and
    a key seen twice is kept once. Documents come first, by namespace in the order found,
    then memory ids (`added_pages`). ValueError with the words the dashboard shows for a
    file with no answer, or a value that is neither answer: one that holds `NaN` or
    `Infinity`, or a key that is no string, too."""
    decoder = json.JSONDecoder(parse_constant=_refuse_constant)
    documents: dict[str, list[str]] = {}
    memories: list[str] = []
    seen: set[tuple[str, str]] = set()
    at, n = 0, 0
    while True:
        while at < len(text) and text[at] in _JSON_SPACE:
            at += 1
        if at == len(text):
            break
        n += 1
        try:
            value, at = decoder.raw_decode(text, at)
        except ValueError:
            raise ValueError(_NOT_AN_ANSWER.format(n=n)) from None
        if isinstance(value, dict) and isinstance(value.get("lines"), list):
            for line in value["lines"]:
                if not isinstance(line, dict):
                    continue
                ns, uri = _key(line.get("namespace"), n), _key(line.get("source_uri"), n)
                if ns and uri and (ns, uri) not in seen:
                    seen.add((ns, uri))
                    documents.setdefault(ns, []).append(uri)
        elif isinstance(value, dict) and isinstance(value.get("entries"), list):
            for entry in value["entries"]:
                memory_id = _key(entry.get("memory_id"), n) if isinstance(entry, dict) else ""
                if memory_id and ("", memory_id) not in seen:
                    seen.add(("", memory_id))
                    memories.append(memory_id)
        else:
            raise ValueError(_NOT_AN_ANSWER.format(n=n))
    if n == 0:
        raise ValueError(_NO_ANSWERS)
    return added_pages(documents, {"": memories})


def read_added_file(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """`parse_added_text` of the file at `path`, as the identifier search wrote it, a
    leading byte order mark dropped as the dashboard's file read drops it."""
    with open(path, encoding="utf-8-sig") as f:
        return parse_added_text(f.read())


def _quoted(text: str) -> str:
    """`text` as one shell word: single-quoted, each quote closed, escaped and reopened."""
    return "'" + text.replace("'", "'\\''") + "'"


_SEARCH_SCRIPT = r"""#!/bin/sh
# The identifier search: every answer is appended to rows.json, the file
# `loom erasure speaker preview --add-rows rows.json` and the dashboard read.
# A form, a namespace and a cursor go to `loom call` as JSON (name:=...): a
# text sent as name=TEXT that starts with @ would be read as a file name.
# The namespaces are held one JSON string a line, split on lines alone and
# never expanded as file names, so a name with a space or a * stays one name.
set -euf
IFS='
'
out=rows.json
err=$(mktemp)
trap 'rm -f "$err"' EXIT
namespaces=''
cursor=null
while :; do
  if [ "$cursor" != null ]; then
    page=$(loom call namespace.list limit:=2000 cursor:="$cursor")
  elif ! page=$(loom call namespace.list limit:=2000 2>"$err"); then
    # Listing the org takes an org admin: refused for that, search the namespaces
    # you hold a role in; any other failure stops the search with its error.
    grep -qF '[AUTH_INSUFFICIENT]' "$err" || { cat "$err" >&2; exit 1; }
    echo 'Searching the namespaces you hold a role in.' >&2
    page=$(loom call namespace.list_mine)
    namespaces=$(printf '%s' "$page" | jq -c '.rows[] | select(.status == "active") | .namespace')
    break
  fi
  namespaces="$namespaces
$(printf '%s' "$page" | jq -c '.rows[].namespace')"
  cursor=$(printf '%s' "$page" | jq -c '.next_cursor')
  [ "$cursor" != null ] || break
done

search() {
  form=$(printf '%s' "$1" | jq -Rs .)
  for ns in $namespaces; do
    cursor=null
    while :; do
      if [ "$cursor" != null ]; then
        page=$(loom call knowledge.grep pattern:="$form" namespace:="$ns" \
          ignore_case:=true limit:=1000 cursor:="$cursor")
      else
        page=$(loom call knowledge.grep pattern:="$form" namespace:="$ns" \
          ignore_case:=true limit:=1000)
      fi
      printf '%s\n' "$page" >> "$out"
      cursor=$(printf '%s' "$page" | jq -c '.next_cursor')
      [ "$cursor" != null ] || break
    done
    offset=0
    while :; do
      page=$(loom call memory.list namespace:="$ns" agent='*' user_id='*' session_id='*' \
        contains:="$form" offset:="$offset")
      printf '%s\n' "$page" >> "$out"
      [ "$(printf '%s' "$page" | jq -r '.truncated')" = true ] || break
      offset=$((offset + $(printf '%s' "$page" | jq -r '.rows_read')))
    done
  done
}

"""


def _printable(form: str) -> bool:
    """Whether `form` holds no control or format character: a chat member sets their own
    display name, and such a character in a printed script would act on the terminal or
    hide what the script says instead of being shown."""
    return not any(unicodedata.category(c) in ("Cc", "Cf") for c in form)


def search_commands(forms: Sequence[str]) -> str:
    """The identifier search as a POSIX shell script for a preview's `search_forms`: per
    form and per namespace the caller lists (`namespace.list`, or for a caller it refuses
    `AUTH_INSUFFICIENT` the namespaces it holds a role in; any other failure stops the
    script), every page of `knowledge.grep` (any case, 1,000 lines a call, following
    `next_cursor`) and of `memory.list` over every agent, user and session (`offset`
    advanced by `rows_read` until `truncated` is false), each answer appended to
    rows.json. A form, a namespace and a cursor are sent as JSON, and the namespaces are
    split on lines alone with no file name expansion, so any name the server answers is
    searched as written. A form that holds a control or format character is left out
    (`_printable`). The dashboard's Copy search commands gives the same bytes."""
    return _SEARCH_SCRIPT + "".join(f"search {_quoted(f)}\n" for f in forms if _printable(f))


# The words of a one-document Remove (`suppressions_remove` with `address`), the same on
# the dashboard and the CLI: what letting the document back does, asked before it runs.
REMOVE_DIALOG = (
    "Loom keeps this document out while its source's version holds the erased person's "
    "identifiers or names, and stores it again by itself at its next sync once they are "
    "gone. Letting it back now stores it at its next sync as it then reads, the person's "
    "identifiers and names included, unless another erasure's entry also holds it, which "
    "Check a link names. Agree this with your privacy owner first."
)
# The server's refusal of a one-document Remove confirmed with the entry id, which a
# server that does not know `address` would take as a removal of the whole entry.
CONFIRM_IS_ENTRY_ID = (
    "A one-document Remove is confirmed with the document's address, not the entry id: "
    "send the address as confirm. Nothing was removed."
)
# A server a release behind does not know `address`: it refuses the address as the
# confirmation (`CONFIRM_REQUIRED`) and removes nothing.
N1_REMOVE_WORDS = "This server cannot remove one document yet; nothing was removed."
# An entry's `documents_held_out` the server could not read (null), the same on the
# dashboard and the CLI: never shown as no document kept out whole.
HELD_OUT_UNREAD = "documents kept out whole not counted (the count could not be read)"


def _added(values: Sequence[str], more: Sequence[str]) -> list[str]:
    """`values` then each of `more` not already among them, order kept."""
    out: list[str] = []
    for v in [*values, *more]:
        if v not in out:
            out.append(v)
    return out


def speaker_request_from_preview(
    preview: Mapping[str, Any],
    *,
    requester: str,
    keep_titles: Collection[str] = (),
    include_naming_decisions: bool = False,
    retitle_later: bool = True,
    reference: str = "",
    report_id: str = "",
    leave_mirrors: Collection[str] = (),
    added_left_out: Collection[str] = (),
) -> dict[str, Any]:
    """The erasure.request body (without `org`) that erases what a speaker preview
    answered. `preview` is {"request": <the speaker_preview body>, "answer": <its answer>},
    the shape `loom erasure speaker preview --save` writes (extra keys ignored); of the
    request only `identifiers` is read. `keep_titles` holds NS/ADDRESS tokens of titles
    the erasure keeps; every other title it may rewrite is rewritten (a Slack channel's
    name is never sent: Slack owns it). The scope names the preview (`preview_id`, whose
    record the server keeps for 90 days) and the namespaces the answer checked, never
    those it left unchecked; its selection holds only the edits, each listed document
    whose selected names are not all its matched names ([] leaves it out), so the body
    never grows with the person's documents. Each chat member id the preview matched
    joins `slack_user_ids`, as it keyed every block the request names; an id the preview
    left out is matched in no block. Each other matched id (a code-host login, or a
    code-host, tracker or wiki user id) joins `upstream_ids` as `<kind>:<id>`: the erasure
    strips the change-history rows a login wrote, erases the items a user id keys, and
    keeps both out of later syncs. Each mirror line is included (`mirrors`), its copies
    erased too, unless `leave_mirrors` names its code. `report_id` names the removal
    request the erasure answers: the erasure takes it and resolves it when it finishes.
    `added_left_out` holds NS/KEY tokens of rows added from the identifier search that the
    erasure leaves, besides those the answer and the saved request carry; every other row
    the preview recorded as added is erased by its label. Leaving out a row the erasure
    does not change (`covered_by_selection`, `matched_name_only`, `not_erased_outside`)
    changes nothing: a covered document goes or stays with the preview's selection, so
    leave it out there (`--skip-document` does both) and preview again, since this body's
    selection is the answer's. With added rows, `answer` is the
    first call's, which names the namespaces, with the `preview_sha256` of the last call
    that added pages to its record: a call with `preview_id` answers `namespaces` [], and
    one that only lists a later page (`added_cursor`) answers `preview_sha256` ''.
    ValueError, before anything is sent, for a token that names no title of the preview or
    a code that names no mirror line of it, and for a preview that names no identifier."""
    request = preview.get("request") or {}
    answer = preview.get("answer") or {}
    given = request.get("identifiers") or {}
    identifiers = {k: _added(list(given.get(k) or []), []) for k in _IDENTIFIER_KEYS}
    namespaces: list[str] = []
    selection: dict[str, dict[str, list[str]]] = {}
    titles: dict[str, dict[str, str]] = {}
    listed: set[str] = set()
    upstream: list[str] = []
    mirrors: dict[str, str] = {}
    for block in answer.get("namespaces") or []:
        ns = str(block["namespace"])
        namespaces.append(ns)
        for r in block.get("resolved") or []:
            identifiers["slack_user_ids"] = _added(
                identifiers["slack_user_ids"], list(r.get("member_ids") or [])
            )
        matched = block.get("matched_ids") or []
        chat = [m["id"] for m in matched if m.get("kind") == CHAT_KIND]
        identifiers["slack_user_ids"] = _added(identifiers["slack_user_ids"], chat)
        other = [f"{m['kind']}:{m['id']}" for m in matched if m.get("kind") != CHAT_KIND]
        upstream = _added(upstream, other)
        for line in block.get("mirrors") or []:
            mirrors[str(line["code"])] = "leave" if line["code"] in leave_mirrors else "include"
        for d in block.get("documents") or []:
            names = list(d.get("selected_names") or [])
            if set(names) != set(d.get("matched_names") or []):
                selection.setdefault(ns, {})[d["source_uri"]] = names
        for t in block.get("titles_naming") or []:
            token = f"{ns}/{t['source_uri']}"
            listed.add(token)
            if t.get("can_retitle"):
                choice = "keep" if token in keep_titles else "retitle"
                titles.setdefault(ns, {})[t["source_uri"]] = choice
    for token in keep_titles:
        if token not in listed:
            raise ValueError(f"keep_titles names no title of this preview: {token}")
    for code in leave_mirrors:
        if code not in mirrors:
            raise ValueError(f"leave_mirrors names no mirror line of this preview: {code}")
    if upstream:
        identifiers["upstream_ids"] = upstream
    if not any(identifiers.values()):
        raise ValueError(_NO_IDENTIFIER)
    scope: dict[str, Any] = {
        "preview_id": str(answer.get("preview_id") or ""),
        "namespaces": namespaces,
        "identifiers": identifiers,
        "selection": selection,
        "titles": titles,
        **({"mirrors": dict(sorted(mirrors.items()))} if mirrors else {}),
        "include_naming_decisions": include_naming_decisions,
        "retitle_later": retitle_later,
    }
    # Sent only when there are any, so a request with none works against an older server.
    carried = [*(answer.get("added_left_out") or []), *(request.get("added_left_out") or [])]
    left_out = _added([str(t) for t in carried], list(added_left_out))
    if left_out:
        scope["added_left_out"] = left_out
    body = {
        "scope_type": "speaker",
        # Compact, in this key order, as the dashboard's builder writes it.
        "scope_value": json.dumps(scope, separators=(",", ":"), ensure_ascii=False),
        "requester": requester,
        "preview_sha256": str(answer.get("preview_sha256") or ""),
        "reference": reference,
    }
    return {**body, "report_id": report_id} if report_id else body


class ExportPages:
    """The later pages of one `erasure.export`, a section at a time, in the order a caller
    writes them: each section's `next` posted with its arguments unchanged until a page
    names none, with the `cursor` of the walk's call before as `last_cursor`, so a later
    section's cursor from the first page stays alive while the sections before it are
    walked. Raises `NotAppliedError` for a first page with no `as_of`: a server a release
    behind answers it, which pages no section and holds no read receipts."""

    def __init__(self, agent: Agent, first: Mapping[str, Any]) -> None:
        if first.get("as_of") is None:
            raise not_applied_error("erasure.export", ["cursor"], stored=False)
        self._agent = agent
        self._first = first
        self._last = ""  # the cursor of the walk's call before

    async def section(self, name: str) -> AsyncIterator[dict[str, Any]]:
        """The pages of section `name` after the first page. Raises `NotAppliedError` for a
        page answered without its `cursor`: a server a release behind answers the first
        page again, which would read its rows twice."""
        call = (self._first.get(name) or {}).get("next")
        while call is not None:
            body = {"org": self._agent.org, **call["arguments"]}
            if self._last:
                body["last_cursor"] = self._last
            page = await self._agent.transport.post(f"/v1/{call['op']}", body)
            if missed := not_applied(page, ["cursor"]):
                raise not_applied_error("erasure.export", missed, stored=False)
            self._last = str(call["arguments"]["cursor"])
            yield page
            call = (page.get(name) or {}).get("next")


class ErasureClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def request(
        self,
        *,
        scope_type: str,
        scope_value: str,
        requester: str,
        urgency: str = "normal",
        reference: str = "",
        preview_sha256: str = "",
    ) -> dict[str, Any]:
        """Submit an erasure request. Returns the request payload with steps. `reference`
        is the request's ticket id, which status and list show and which the admins of a
        legal hold's namespace read while the hold keeps a document the erasure reaches;
        never the person's name or email. `preview_sha256`, for scope_type speaker only, is
        the hash the speaker preview answered (`request_speaker_from_preview` sends it from
        a saved preview)."""
        payload = {
            "org": self._agent.org,
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": requester,
            "urgency": urgency,
        }
        if reference:
            payload["reference"] = reference
        if preview_sha256:
            payload["preview_sha256"] = preview_sha256
        return await self._agent.transport.post("/v1/erasure.request", payload)

    async def request_speaker_from_preview(
        self,
        preview: Mapping[str, Any],
        *,
        requester: str,
        keep_titles: Collection[str] = (),
        include_naming_decisions: bool = False,
        retitle_later: bool = True,
        reference: str = "",
        report_id: str = "",
        leave_mirrors: Collection[str] = (),
    ) -> dict[str, Any]:
        """Erase the words a speaker preview answered: posts
        `speaker_request_from_preview(...)`. The answer is `in_progress`; follow it with
        `status`. PRECONDITION_FAILED `preview_stale` when the person's words in a
        selected document or an added row changed since the preview, the preview holds
        an added row the caller may not read, or the preview expired or was made before an
        upgrade: preview again. OVERLOADED
        `rollout_incomplete` until every server runs a version that erases a person the
        way this one does: try again in a minute."""
        body = speaker_request_from_preview(
            preview,
            requester=requester,
            keep_titles=keep_titles,
            include_naming_decisions=include_naming_decisions,
            retitle_later=retitle_later,
            reference=reference,
            report_id=report_id,
            leave_mirrors=leave_mirrors,
        )
        return await self._agent.transport.post(
            "/v1/erasure.request", {"org": self._agent.org, **body}
        )

    async def request_user_id(
        self,
        user_id: str,
        *,
        requester: str,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        """Erase every row filed under `user_id` (the end user an agent or an end-user
        token named), in every namespace of the org. What a person wrote under their own
        account is filed under another user id, usually `-`, and stays; the answer's
        `memories_written_left` counts those memories by namespace, and a namespace
        erasure removes them."""
        return await self.request(
            scope_type="user_id",
            scope_value=user_id,
            requester=requester,
            urgency=urgency,
        )

    async def request_namespace(
        self,
        namespace: str,
        *,
        requester: str,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        return await self.request(
            scope_type="namespace",
            scope_value=namespace,
            requester=requester,
            urgency=urgency,
        )

    async def status(self, erasure_id: str) -> dict[str, Any] | None:
        result = await self._agent.transport.post("/v1/erasure.status", {"erasure_id": erasure_id})
        if not result.get("found"):
            return None
        return result

    async def export(
        self,
        *,
        scope_type: str,
        scope_value: str,
        requester: str,
        include_tombstoned: bool = True,
        section_limit: int = 10_000,
        cursor: str = "",
        last_cursor: str = "",
    ) -> dict[str, Any]:
        """Export the data Loom holds about a subject (data portability): one page.

        `scope_type` is `user_id`, `namespace`, `namespace_list`, or `speaker` with the
        request a preview's answer builds as `scope_value` (`speaker_request_from_preview`).
        The answer holds `counts`, `as_of` and each section of the scope, at most
        `section_limit` rows each; a section with more names the call for its next page
        in its `next`, which `export_pages` follows. `cursor` is a section's
        `next.arguments.cursor`: the call then answers that section alone, as of the first
        page. `last_cursor` is the `cursor` of the export's call before, which keeps a
        later section's cursor from the first page alive while the sections before it
        are walked."""
        body: dict[str, Any] = {
            "org": self._agent.org,
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": requester,
            "include_tombstoned": include_tombstoned,
            "section_limit": section_limit,
        }
        if cursor:
            body["cursor"] = cursor
        if last_cursor:
            body["last_cursor"] = last_cursor
        return await self._agent.transport.post("/v1/erasure.export", body)

    def export_pages(self, first: Mapping[str, Any]) -> ExportPages:
        """The later pages of the export whose first page is `first`, read a section at a
        time (`ExportPages.section`). Raises `NotAppliedError` for a first page a server a
        release behind answered."""
        return ExportPages(self._agent, first)

    async def export_user_id(
        self, user_id: str, *, requester: str, include_tombstoned: bool = True
    ) -> dict[str, Any]:
        return await self.export(
            scope_type="user_id",
            scope_value=user_id,
            requester=requester,
            include_tombstoned=include_tombstoned,
        )

    async def export_namespace(self, namespace: str, *, requester: str) -> dict[str, Any]:
        return await self.export(
            scope_type="namespace",
            scope_value=namespace,
            requester=requester,
        )

    async def speaker_preview(
        self,
        *,
        namespaces: list[str],
        emails: Sequence[str] = (),
        slack_user_ids: Sequence[str] = (),
        speaker_names: Sequence[str] = (),
        upstream_ids: Sequence[str] = (),
        left_out_slack_user_ids: Sequence[str] = (),
        selection: Mapping[str, Mapping[str, list[str]]] | None = None,
        earlier: Mapping[str, Mapping[str, list[str]]] | None = None,
        earlier_revisions: Mapping[str, Mapping[str, int]] | None = None,
        preview_id: str | None = None,
        added_rows: Sequence[Mapping[str, Any]] = (),
        added_cursor: str | None = None,
        from_erasure: str | None = None,
        carried_cursor: str | None = None,
    ) -> dict[str, Any]:
        """Preview one person's words and items across sources: the meeting, chat and
        written-thread documents and turns that match, each upstream id matched with the
        step that found it (`matched_ids`, in clear for you only), a repository's
        change-history rows by their login (`code_rows`), the mirrors of per-item sources,
        what could not be checked, names they may appear under, titles naming them,
        documents on legal hold, the decisions that quote or name them, the documents,
        memories and shadow rows built from their items that quote or name them
        (`derived_rows`), and the forms a text may name them by (`search_forms`).
        `upstream_ids` are KIND:ID accounts: a code-host login (github:octo), which finds
        change-history rows, or a user id (github:id:<number>, linear:<user id>,
        notion:<user id>), which finds the issues, comments and pages it wrote.
        `left_out_slack_user_ids` are member ids the preview found from an email that are
        not this person's: no block matches by them, and the request
        `speaker_request_from_preview` builds leaves them out. `["*"]` searches every
        namespace with meetings, chats or their change history (org admin); past the setting
        `erasure_preview_org_max_namespaces` it is refused 422 `preview_org_too_large`, so
        name the namespaces, 500 a call.
        Changes nothing in the sources: it writes an audit row with hashed identifiers and
        its record (addresses and hashes, kept 90 days), and answers the record's
        `preview_id`, which `speaker_request_from_preview` puts in the erasure request.
        `added_rows` are pages of the rows the identifier search found (`read_added_file`,
        at most 20 a call): each is read again and listed with the lines that name the
        person, a page of the list a call (`added_next` names the next). With `preview_id`
        the pages are added to that preview's record without previewing again; send the
        same identifiers. Such a call answers no namespaces, and one that only lists a
        later page (`added_cursor`) answers `preview_sha256` '': keep the first answer,
        with the hash of the last call that added pages, for
        `speaker_request_from_preview`. Each call's `degraded` names rows it could not
        check. `from_erasure` previews again with a completed erasure's added rows and
        leave-outs, as many pages a call as `added_rows` leaves of 20: while the answer
        names `carried_next`, send its arguments (`preview_id` and `carried_cursor`) to
        carry the rest, and keep the last call's hash and `added_left_out`."""
        identifiers: dict[str, Any] = {
            "emails": list(emails),
            "slack_user_ids": list(slack_user_ids),
            "speaker_names": list(speaker_names),
        }
        # Sent only when given, so a preview without them works against an older server.
        if upstream_ids:
            identifiers["upstream_ids"] = list(upstream_ids)
        if left_out_slack_user_ids:
            identifiers["left_out_slack_user_ids"] = list(left_out_slack_user_ids)
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespaces": list(namespaces),
            "identifiers": identifiers,
        }
        for key, value in (
            ("selection", selection),
            ("earlier", earlier),
            ("earlier_revisions", earlier_revisions),
        ):
            if value:
                payload[key] = {ns: dict(by_uri) for ns, by_uri in value.items()}
        if added_rows:
            payload["added_rows"] = [dict(p) for p in added_rows]
        for key, text in (
            ("preview_id", preview_id),
            ("added_cursor", added_cursor),
            ("from_erasure", from_erasure),
            ("carried_cursor", carried_cursor),
        ):
            if text:
                payload[key] = text
        return await self._agent.transport.post("/v1/erasure.speaker_preview", payload)

    async def suppressions_list(
        self,
        *,
        namespace: str,
        person_email: str = "",
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """The words speaker erasures keep out of `namespace`'s later syncs: one entry per
        erased person, newest first, with its erasure, date, reference and counts, never
        an identifier. `person_email` lists only that person's entry (Loom matches the
        email's hash). Pass the answer's `next_cursor` as `cursor` for the next page."""
        payload: dict[str, Any] = {"org": self._agent.org, "namespace": namespace, "limit": limit}
        if person_email:
            payload["person_email"] = person_email
        if cursor:
            payload["cursor"] = cursor
        return await self._agent.transport.post("/v1/erasure.suppressions_list", payload)

    async def suppressions_remove(
        self, *, namespace: str, entry_id: str, confirm: str, address: str | None = None
    ) -> dict[str, Any]:
        """Stop keeping one erased person's words out of `namespace`'s later syncs.
        `confirm` is the entry id again. Documents already rewritten stay as they are;
        the answer's `returns` says what comes back. `removed` is False for an entry
        already removed.

        With `address` (a link or a stored address), let only that document back in at
        its next sync: `confirm` is the address again, which the server compares with
        it. The entry id as `confirm` raises ValueError (`CONFIRM_IS_ENTRY_ID`) before
        any request, since a server a release behind would remove the whole entry; that
        server's refusal of the address (`CONFIRM_REQUIRED`) raises `NotAppliedError` in
        `N1_REMOVE_WORDS`, nothing removed: resending with the entry id would remove the
        whole entry."""
        body = {
            "org": self._agent.org,
            "namespace": namespace,
            "entry_id": entry_id,
            "confirm": confirm,
        }
        if address is None:
            return await self._agent.transport.post("/v1/erasure.suppressions_remove", body)
        if confirm == entry_id:
            raise ValueError(CONFIRM_IS_ENTRY_ID)
        try:
            return await self._agent.transport.post(
                "/v1/erasure.suppressions_remove", {**body, "address": address}
            )
        except LoomError as e:
            if e.code != "CONFIRM_REQUIRED":
                raise
            # The request id finds the refusal in the server's ledger. The older server's
            # detail stays behind: its message asks for the entry id as the confirmation.
            err = NotAppliedError(N1_REMOVE_WORDS, ("address",))
            err.request_id, err.status = e.request_id, e.status
            raise err from e

    # Last in the class: below it `list` names this method in annotations.
    async def list(
        self,
        *,
        limit: int = 50,
        status: str | None = None,
        cursor: str | None = None,
        person_email: str = "",
    ) -> dict[str, Any]:
        """Recent erasures, newest first. `person_email` finds the speaker erasures of the
        person with this email (admins; Loom matches the email's hash)."""
        payload: dict[str, Any] = {"org": self._agent.org, "limit": limit}
        if status:
            payload["status"] = status
        if cursor:
            payload["cursor"] = cursor
        if person_email:
            payload["person_email"] = person_email
        return await self._agent.transport.post("/v1/erasure.list", payload)


__all__ = [
    "CHAT_KIND",
    "CONFIRM_IS_ENTRY_ID",
    "HELD_OUT_UNREAD",
    "N1_REMOVE_WORDS",
    "REMOVE_DIALOG",
    "ErasureClient",
    "ExportPages",
    "speaker_request_from_preview",
]
