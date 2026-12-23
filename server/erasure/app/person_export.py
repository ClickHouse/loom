"""`erasure.export` of one person, from a preview (scope `speaker`;
docs/architecture/speaker-erasure.md#exporting-a-person).

The scope value is the request a preview's answer builds, whose `preview_id` names the
record the preview wrote. Who may preview its namespaces may export it
(`speaker_preview.authorized_namespaces`), and every page asks again. The record decides
what is exported, as the requester reads it now:

- `items`: each document the preview listed and the request keeps, with only the person's
  passages, the turns the record lists read from the current text, as the request
  narrows them;
- `derived_rows` and `decisions`: the derived documents, memories and shadow rows that
  quote or name the person, and the decisions that quote them, in a namespace the
  requester administers (a shadow row only where it reads every namespace of its label),
  with their current text, each once however many namespaces' items it was found from;
- `added_rows`: the rows the requester added from the identifier search and kept, as
  `speaker_added.exported` reads them; a row the preview's selection covers is an item
  already.

Each section walks the record in (namespace, key) order, a page at a time. A namespace of
the request the record no longer holds is `unchecked`. The person's upstream ids are
answered as hashes with their steps, never in clear, and the fixed words of the
requester's view close the export, the same bytes whatever the person holds.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import Any, Final, cast

from server.auth import aliases, authz
from server.auth.jwt import AuthInfo
from server.core import label_scope
from server.core.errors import PreconditionFailedError
from server.core.naming import is_shadow, shadow_of, target_of
from server.erasure.api.erasure import ExportMatchedId, ExportPersonScope
from server.erasure.app import speaker_added, speaker_preview
from server.erasure.domain.keep_out import FormKind
from server.erasure.domain.scope_sentences import (
    EXPORT_OUTSIDE_SENTENCE,
    SCOPE_SENTENCES,
    USER_ERASURE_SENTENCE,
    View,
)
from server.erasure.domain.scopes import SpeakerScope, parse_speaker_scope
from server.erasure.domain.speaker_match import DERIVED_KINDS, turn_body, turn_sha256
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store.speaker_items import Item, key_of
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import normalize_name
from server.memory.domain.lineage import MemoryKey
from server.operations.base import Role

LOAD_PAGE: Final = 20  # not a setting: documents one head read loads, as the preview does
_GONE: Final = (
    "This preview's record holds none of these namespaces: a preview is kept 90 days. "
    "Preview the person again and export from that preview."
)
# What an added row's label says when the preview's selection covers it: an item already.
_COVERED: Final = "covered_by_selection"


@dataclass(frozen=True, slots=True)
class Person:
    """What every page of one person's export reads by."""

    org: str
    scope: SpeakerScope  # the request form: clear identifiers
    namespaces: tuple[str, ...]  # the request's namespaces the record holds, sorted
    unchecked: tuple[str, ...]  # those it no longer holds
    view: View
    org_wide: bool
    loom_users: tuple[str, ...]  # the person's emails a Loom principal holds
    forms: Mapping[str, FormKind]  # how each form the identifier search reads writes the person

    @property
    def preview_id(self) -> str:
        return self.scope.preview_id

    @property
    def user_ids(self) -> tuple[str, ...]:
        """The Loom user ids whose per-user sections the export holds: an org-wide
        export's alone."""
        return self.loom_users if self.org_wide else ()


def _view(org: str, caller: AuthInfo | None) -> View:
    if caller is None or caller.has_role(Role.PLATFORM_ADMIN):
        return "platform_admin"
    return "org_admin" if authz.org_wide_admin(caller, org) else "namespace_admin"


async def person(org: str, scope_value: str, caller: AuthInfo | None) -> Person:
    """The export's person: the caller authorized on every namespace of the request as a
    preview of them is, then the record read for the namespaces it still holds. A record
    that holds none of them refuses `preview_stale`. A directory or principal check that
    cannot be read raises: the export never guesses who is a Loom user."""
    scope = parse_speaker_scope(scope_value)
    await speaker_preview.authorized_namespaces(org, scope.namespaces, caller)
    held: list[str] = []
    unchecked: list[str] = []
    for ns in sorted(scope.namespaces):
        marker = await speaker_items.preview_marker(
            org, scope.preview_id, ns, younger_than=speaker_items.PREVIEW_COPYABLE
        )
        (held if marker is not None else unchecked).append(ns)
    if not held:
        raise PreconditionFailedError(_GONE, reason="preview_stale")
    record = await speaker_added.person_record(org, scope.preview_id)
    loom_users = [
        e for e in dict.fromkeys(scope.emails) if await aliases.held_by_loom_principal(org, e)
    ]
    return Person(
        org=org,
        scope=scope,
        namespaces=tuple(held),
        unchecked=tuple(unchecked),
        view=_view(org, caller),
        org_wide=caller is None or authz.org_wide_admin(caller, org),
        loom_users=tuple(loom_users),
        forms=record.forms if record is not None else {},
    )


async def receipt_people(p: Person) -> list[str]:
    """The values read receipts name the person by, lower-cased as `audit.reads` matches
    them: each email, each chat member id and email as an unmapped id, and every spelling
    the directory ties to a Loom user's email, their user id among them."""
    out = {e.lower() for e in p.scope.emails}
    out |= {f"unmapped:{v}".lower() for v in (*p.scope.emails, *p.scope.slack_user_ids)}
    for email in p.loom_users:
        out |= {s.lower() for s in await aliases.spellings(p.org, email)}
    return sorted(out)


def fields(p: Person, matched: list[ExportMatchedId]) -> dict[str, Any]:
    """The first page's fields beside its sections."""
    return {
        "matched_ids": matched,
        "unchecked": list(p.unchecked),
        "scope": ExportPersonScope(namespaces=list(p.namespaces), user_ids=list(p.user_ids)),
        "scope_sentence": f"{SCOPE_SENTENCES[p.view]} {EXPORT_OUTSIDE_SENTENCE}",
        "user_erasure_sentence": USER_ERASURE_SENTENCE,
    }


async def matched_ids(p: Person) -> list[ExportMatchedId]:
    """The upstream ids the preview matched in the namespaces exported, as hashes with
    the step that found each, once each: one record row a namespace, read a page at a
    time across them."""
    seen: dict[tuple[str, str], ExportMatchedId] = {}
    held = set(p.namespaces)
    after: speaker_items.After = None
    page = speaker_items.WRITE_PAGE
    while rows := await speaker_items.items_page(
        p.org, p.preview_id, speaker_items.PREVIEW_IDS, after, page
    ):
        for _kind, ns, _key, value in rows:
            if ns not in held:
                continue
            for i in json.loads(value or "{}").get("ids") or ():
                m = ExportMatchedId(
                    kind=str(i["kind"]), id_sha256=str(i["id_sha256"]), step=str(i["step"])
                )
                seen.setdefault((m.kind, m.id_sha256), m)
        if len(rows) < page:
            break
        after = (rows[-1][1], rows[-1][2])
    return [seen[k] for k in sorted(seen)]


# ============================================================
# The sections
# ============================================================

Page = tuple[list[dict[str, Any]], dict[str, Any] | None]


async def page(p: Person, section: str, after: Mapping[str, Any] | None, limit: int) -> Page:
    """One page of a person section from `after` (None: its first): its rows, and the
    position of the next page (None on the last)."""
    position = None if after is None else (str(after["ns"]), str(after["key"]))
    if section == "items":
        return await _items(p, position, limit)
    if section == "added_rows":
        return await _added(p, position, limit)
    return await _derived(p, section, position, limit)


def _next(
    rows: Sequence[tuple[Any, ...]], more: bool, ns_at: int, key_at: int
) -> dict[str, Any] | None:
    return {"ns": rows[-1][ns_at], "key": rows[-1][key_at]} if more and rows else None


async def _record_rows(
    p: Person, kind: str, after: tuple[str, str] | None, want: int
) -> list[Item]:
    """Up to `want` record rows of `kind`, in (namespace, key) order over the exported
    namespaces, after `after`."""
    out: list[Item] = []
    for ns in p.namespaces:
        if after is not None and ns < after[0]:
            continue
        key = after[1] if after is not None and ns == after[0] else None
        while len(out) < want:
            n = min(want - len(out), speaker_items.WRITE_PAGE)
            rows = await speaker_items.preview_page(p.org, p.preview_id, kind, ns, key, n)
            out += rows
            if len(rows) < n:
                break
            key = rows[-1][2]
        if len(out) >= want:
            break
    return out


async def _items(p: Person, after: tuple[str, str] | None, limit: int) -> Page:
    rows = await _record_rows(p, speaker_items.PREVIEW_DOC, after, limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    out: list[dict[str, Any]] = []
    for ns, group in groupby(rows, key=lambda r: r[1]):
        recorded = {key: json.loads(value or "{}") for _k, _n, key, value in group}
        out += await _namespace_items(p, ns, recorded)
    return out, _next(rows, more, 1, 2)


def _selected(p: Person, ns: str, uri: str) -> frozenset[str] | None:
    """The labels the request narrows a document to, normalized (empty: left out); None
    when it keeps every turn the preview listed."""
    chosen = p.scope.selection.get(ns, {}).get(uri)
    return None if chosen is None else frozenset(normalize_name(c) for c in chosen)


async def _namespace_items(
    p: Person, ns: str, recorded: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The namespace's recorded documents the request keeps, each with the person's
    passages in its current text; a document the store no longer holds is left out."""
    # person-only: an admin's export of a person serves the person's turns in the text
    kept = [u for u in recorded if _selected(p, ns, u) != frozenset()]
    loaded: dict[str, docs.LoadedDoc] = {}
    for deleted in (False, True):
        uris = [u for u in kept if bool(recorded[u].get("deleted")) is deleted]
        load = docs.load_deleted if deleted else docs.load_current
        for i in range(0, len(uris), LOAD_PAGE):
            loaded.update(await load(p.org, ns, uris[i : i + LOAD_PAGE]))
    out: list[dict[str, Any]] = []
    for uri in kept:
        d = loaded.get(uri)
        if d is None:
            continue
        v = recorded[uri]
        hashes = {str(t.get("hash")) for t in v.get("turns") or ()}
        labels = _selected(p, ns, uri)
        passages = []
        for t in d.turn_map.turns:
            body = turn_body(d.text, t)
            if turn_sha256(t.speaker, body) not in hashes:
                continue
            if labels is not None and normalize_name(t.speaker) not in labels:
                continue
            passages.append({"speaker": t.speaker, "said_at": t.said_at, "text": body})
        out.append(
            {
                "namespace": ns,
                "source_uri": uri,
                "title": d.row.title,
                "source_name": d.source_name,
                "item_type": d.item_type,
                "item_time": d.item_time,
                "revision": d.row.revision,
                "deleted": bool(v.get("deleted")),
                "passages": passages,
            }
        )
    return out


def _admin_check(p: Person) -> Callable[[str], Awaitable[bool]]:
    """Whether the requester administers a namespace: those exported, else the gate's
    answer, asked once a namespace. A check that could not be read leaves the namespace's
    rows out and marks the request the server's: the export is narrower than its reach."""
    known: dict[str, bool] = dict.fromkeys(p.namespaces, True)

    async def may(ns: str) -> bool:
        if ns not in known:
            known[ns] = await authz.row_in_scope(p.org, ns, Role.ADMIN)
        return known[ns]

    return may


async def _derived(p: Person, section: str, after: tuple[str, str] | None, limit: int) -> Page:
    """The derived rows (`derived_rows`) or the quoting decisions (`decisions`) the
    record found, each under the first exported namespace whose items it was found from,
    so a row is served once."""
    rows = await _record_rows(p, speaker_items.PREVIEW_DERIVED, after, limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    holders = await speaker_items.preview_holders(
        p.org, p.preview_id, speaker_items.PREVIEW_DERIVED, [key for _k, _n, key, _v in rows]
    )
    exported = set(p.namespaces)
    wanted: list[tuple[str, dict[str, Any]]] = []
    for _k, ns, key, value in rows:
        if min(exported.intersection(holders.get(key, ())), default=ns) != ns:
            continue
        v = json.loads(value or "{}")
        kind, basis = str(v.get("kind") or ""), str(v.get("basis") or "")
        if section == "decisions":
            if kind == "decision" and basis == "quotes":
                wanted.append((key, v))
        elif kind in DERIVED_KINDS and basis in ("quotes", "names"):
            wanted.append((key, v))
    may = _admin_check(p)
    reached = [(key, v) for key, v in wanted if await may(_target(key, v))]
    out = (
        await _decision_rows(p, reached)
        if section == "decisions"
        else await _derived_rows(p, reached)
    )
    return out, _next(rows, more, 1, 2)


def _target(key: str, v: Mapping[str, Any]) -> str:
    """The namespace a recorded row is served from: a shadow row's target."""
    if v.get("kind") == "decision":
        return key_of(key)[0]
    return target_of(str(v.get("namespace") or ""))


async def _decision_rows(
    p: Person, reached: Sequence[tuple[str, Mapping[str, Any]]]
) -> list[dict[str, Any]]:
    # person-only: an admin's export of a person serves the decisions that quote them
    keys = [key_of(key) for key, _v in reached]
    heads = await derived_rows.memory_heads_at(p.org, keys)
    out: list[dict[str, Any]] = []
    for (_key, v), k in zip(reached, keys, strict=True):
        h = heads.get(k)
        if h is None or h.gone:
            continue
        out.append(
            {
                "namespace": k[0],
                "key": k[4],
                "memory_id": h.memory_id,
                "basis": "quotes",
                "sources": list(v.get("source_keys") or ()),
                "text": h.value,
            }
        )
    return out


async def _derived_rows(
    p: Person, reached: Sequence[tuple[str, Mapping[str, Any]]]
) -> list[dict[str, Any]]:
    """Each reached derived row with its current text; a shadow row only where the
    requester reads every namespace of its label, one gone since never."""
    # person-only: an admin's export of a person serves the derived rows that quote them
    parsed = [(derived_rows.parse_key(key)[1], v) for key, v in reached]
    memories = [cast(MemoryKey, parts) for parts, v in parsed if v.get("kind") != "document"]
    heads = await derived_rows.memory_heads_at(p.org, memories)
    pages: dict[str, list[str]] = {}
    for parts, v in parsed:
        if v.get("kind") == "document":
            pages.setdefault(parts[0], []).append(parts[1])
    documents = {ns: await docs.derived_heads(p.org, ns, uris) for ns, uris in pages.items()}
    shadows = _Shadows(p.org)
    out: list[dict[str, Any]] = []
    for parts, v in parsed:
        common = {
            "kind": v.get("kind"),
            "basis": v.get("basis"),
            "path": v.get("path") or "",
        }
        if v.get("kind") == "document":
            row = documents.get(parts[0], {}).get(parts[1])
            if row is None:
                continue
            out.append(
                {
                    **common,
                    "namespace": parts[0],
                    "key": parts[1],
                    "title": row.title,
                    "text": row.content,
                }
            )
            continue
        h = heads.get(cast(MemoryKey, parts))
        if h is None or h.gone:
            continue
        if is_shadow(h.namespace) and not await shadows.reads(h.namespace, h.label_set_id):
            continue
        out.append(
            {
                **common,
                "namespace": target_of(h.namespace),
                "key": h.memory_key,
                "memory_id": h.memory_id,
                "text": h.value,
            }
        )
    return out


class _Shadows:
    """Whether the requester reads every namespace of a shadow row's label: its label set
    is one the request may read in the target's shadow, read once a target."""

    def __init__(self, org: str) -> None:
        self._org = org
        self._ids: dict[str, frozenset[int]] = {}

    async def reads(self, shadow: str, label_set_id: int) -> bool:
        target = target_of(shadow)
        if target not in self._ids:
            scope = await label_scope.scope(self._org, [target])
            self._ids[target] = frozenset(scope.shadows.get(shadow_of(target), ()))
        return label_set_id in self._ids[target]


async def _added(p: Person, after: tuple[str, str] | None, limit: int) -> Page:
    rows = await speaker_added.recorded_page(p.org, p.preview_id, after, limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    left = set(p.scope.added_left_out)
    kept = [
        (ns, key, v)
        for ns, key, v in rows
        if f"{ns}/{key}" not in left and v.get("label") != _COVERED
    ]
    return await speaker_added.exported(p.org, kept, p.forms), _next(rows, more, 0, 1)


__all__ = ["Person", "fields", "matched_ids", "page", "person", "receipt_people"]
