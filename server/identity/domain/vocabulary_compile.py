"""A namespace's deliverable vocabulary entries compiled once for matching and rendering:
each entry with its refs' places and states, every name and alias folded into match keys,
the first-token index over them, and the entries by file path
(docs/architecture/team-vocabulary.md#the-vocabulary-cache).

Pure: no I/O. `repo_names` and the ref state rows are plain data the caller read.
"""

from __future__ import annotations

import itertools
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from server.code.domain.anchor import names_symbol
from server.identity.domain import relations
from server.identity.domain.code_refs import split_stored
from server.identity.domain.ontology_layers import served_description
from server.identity.domain.vocabulary import DESCRIPTION_CHARS, deliverable
from server.identity.domain.vocabulary_fold import code_only, fold_tokens
from server.identity.domain.vocabulary_match import Matcher, MatchKey

# The characters of a description the build reads: enough that a stored text longer than
# DESCRIPTION_CHARS is still longer once its whitespace is folded.
DESCRIPTION_READ: Final = 4 * DESCRIPTION_CHARS
# The ref states that mark a line possibly stale.
STALE_STATES: Final = ("changed", "missing")

# The type links of a namespace where no delivered type names a parent type.
_NO_PARENTS: Final[Mapping[str, str]] = MappingProxyType({})

# Each compiled vocabulary's number in this process, the manifest cache's key: a new
# build never answers an older build's manifest.
_stamps = itertools.count(1)


@dataclass(frozen=True, slots=True)
class VocabRef:
    stored: str  # id form, as the entry stores it
    repo_id: str
    repo_name: str  # owner/name; '' for a repository the registry does not name
    path: str  # the current place: where the follow last found the code
    symbol: str
    declared_path: str  # the place the admin wrote
    declared_symbol: str
    shown_state: str  # pending until the ref has a state row
    change_kind: str  # with changed: signature, members or columns
    confirmed: bool  # an admin confirmed the ref since it was accepted


@dataclass(frozen=True, slots=True)
class VocabEntry:
    id: str  # '<kind>/<name>'
    kind: str
    name: str
    aliases: tuple[str, ...]  # as the list serves them, the seed's where a relation follows it
    description: str  # shown_description: at most DESCRIPTION_CHARS
    usage_notes: str
    transitive: bool
    parent: str  # entity_type: its parent type, '' for none
    inverse: str  # relation_verb: the inverse it serves, the seed's where it follows the seed
    refs: tuple[VocabRef, ...]
    keys_text: frozenset[str]  # vocabulary_fold.key_text of the name and every alias
    code_only: bool  # vocabulary_fold.guarded: no prompt in plain prose names it


@dataclass(frozen=True, slots=True)
class CompiledVocabulary:
    entries: tuple[VocabEntry, ...]  # kind, name order, at most vocabulary_entries_max
    by_id: Mapping[str, VocabEntry]
    matcher: Matcher
    # (repo_id, path) -> indexes of the entries with a ref there, current or declared
    by_path: Mapping[tuple[str, str], tuple[int, ...]]
    keys: tuple[MatchKey, ...]
    capped: int  # deliverable entries left out past the cap
    last_id: str  # the last compiled entry's id when capped, else ''
    # Fixed per build, so a pack does not walk every ref for them: the repositories the
    # refs name, and the entries with a ref in STALE_STATES.
    repo_ids: frozenset[str]
    stale_count: int
    weight: int  # estimated bytes: the vocabulary cache's weigh
    stamp: int  # this build's number in the process


def shown_description(text: str) -> str:
    """The description as a line shows it: whitespace folded and, past DESCRIPTION_CHARS,
    cut at the last word boundary within one character less and ended with `…`, so a cut
    clause never reads as whole and the line stays within what every budget counts."""
    text = " ".join(text.split())
    if len(text) <= DESCRIPTION_CHARS:
        return text
    head = text[: DESCRIPTION_CHARS - 1]
    if text[DESCRIPTION_CHARS - 1] != " " and " " in head:
        head = head[: head.rindex(" ")]
    return head.rstrip(" ,;:") + "…"


def compile_vocabulary(
    rows: Sequence[Mapping[str, Any]],
    states: Sequence[Mapping[str, Any]],
    *,
    repo_names: Mapping[str, str],
    entries_max: int,
    total: int | None = None,
    parents: Mapping[str, str] = _NO_PARENTS,
) -> CompiledVocabulary | None:
    """The deliverable entries of `rows`, the first `entries_max` in kind and name order;
    None when none is deliverable. `total` is how many deliverable entries the namespace
    holds when the read was cut short (None: `rows` holds them all). A state row counts
    only for an entry that still stores its `declared` ref. `parents` is the type tree's
    link of each entity type below another (`TypeTree.parent`): a line names that parent
    type alone, so a stored one the tree cuts (not accepted, or on a cycle) is not named."""
    ready = sorted(
        (
            r
            for r in rows
            if deliverable(
                str(r["status"]), str(r.get("usage_notes") or ""), r.get("code_refs") or ()
            )
        ),
        key=lambda r: (str(r["kind"]), str(r["name"])),
    )
    if not ready:
        return None
    by_ref = _states_by_ref(states)
    compiled = ready[:entries_max]
    capped = max(len(ready), total or 0) - len(compiled)
    entries: list[VocabEntry] = []
    keys: list[MatchKey] = []
    by_path: dict[tuple[str, str], list[int]] = {}
    repo_ids: set[str] = set()
    stale_count = 0
    weight = 512
    for i, row in enumerate(compiled):
        entry, folds = _entry(row, by_ref, repo_names, parents.get(str(row["name"]), ""))
        entries.append(entry)
        keys.extend(MatchKey(t, code_only(t), i, alias) for t, alias in folds.items())
        for ref in entry.refs:
            repo_ids.add(ref.repo_id)
            for path in dict.fromkeys((ref.path, ref.declared_path)):
                by_path.setdefault((ref.repo_id, path), []).append(i)
        stale_count += any(r.shown_state in STALE_STATES for r in entry.refs)
        weight += 200 * len(folds) + 160 * len(entry.refs) + 2 * _chars(entry)
    return CompiledVocabulary(
        entries=tuple(entries),
        by_id={e.id: e for e in entries},
        matcher=Matcher(keys),
        by_path={k: tuple(dict.fromkeys(v)) for k, v in by_path.items()},
        keys=tuple(keys),
        capped=capped,
        last_id=entries[-1].id if capped else "",
        repo_ids=frozenset(repo_ids),
        stale_count=stale_count,
        weight=weight,
        stamp=next(_stamps),
    )


def compile_entry(
    row: Mapping[str, Any],
    states: Sequence[Mapping[str, Any]],
    *,
    repo_names: Mapping[str, str],
) -> VocabEntry:
    """One entry as compile_vocabulary builds it, deliverable or not: the try op's
    preview renders it with the line delivery prints. It names the parent type the row
    holds, the one the edit would store; delivery names it only while the type tree links
    it (`compile_vocabulary`'s `parents`)."""
    return _entry(row, _states_by_ref(states), repo_names, str(row.get("parent_type") or ""))[0]


_StateKey = tuple[str, str, str]  # (kind, name, declared ref)


def _states_by_ref(states: Sequence[Mapping[str, Any]]) -> dict[_StateKey, Mapping[str, Any]]:
    return {(str(s["kind"]), str(s["name"]), str(s["declared"])): s for s in states}


def _entry(
    row: Mapping[str, Any],
    by_ref: Mapping[_StateKey, Mapping[str, Any]],
    repo_names: Mapping[str, str],
    parent: str,
) -> tuple[VocabEntry, dict[tuple[str, ...], str]]:
    """The entry, and its match keys: each distinct fold of its name and aliases with the
    alias it came from ('' for the name), the name first. `parent` is the parent type an
    entity type's line names."""
    kind, name = str(row["kind"]), str(row["name"])
    # A relation verb serves its relation's inverse and aliases, the seed's where it follows
    # the seed, as the list does (`relations.inherited`); a row this build cannot parse, and
    # any other kind, its stored aliases.
    rel = relations.from_row(row) if kind == "relation_verb" else None
    served = relations.inherited(rel) if rel is not None else None
    aliases = (
        served.aliases if served is not None else tuple(str(a) for a in row.get("aliases") or ())
    )
    folds: dict[tuple[str, ...], str] = {}
    # vocabulary_fold.guarded over the folds made here: every spelling one common word
    guarded = True
    for spelling, alias in ((name, ""), *((a, a) for a in aliases)):
        tokens = tuple(sys.intern(t) for t in fold_tokens(spelling))
        guarded = guarded and code_only(tokens)
        if tokens:
            folds.setdefault(tokens, alias)
    refs = tuple(
        _ref(stored, by_ref.get((kind, name, stored)), repo_names)
        for stored in row.get("code_refs") or ()
    )
    entry = VocabEntry(
        id=f"{kind}/{name}",
        kind=kind,
        name=name,
        aliases=aliases,
        description=shown_description(served_description(row)),
        usage_notes=str(row.get("usage_notes") or ""),
        transitive=bool(row.get("transitive")),
        parent=parent if kind == "entity_type" else "",
        inverse=served.inverse if served is not None else "",
        refs=refs,
        keys_text=frozenset("_".join(t) for t in folds),
        code_only=guarded,
    )
    return entry, folds


def _ref(stored: str, state: Mapping[str, Any] | None, repo_names: Mapping[str, str]) -> VocabRef:
    """A stored ref at its current place: the state row's, or the declared one while the
    ref has no row (pending)."""
    repo_id, path, symbol = split_stored(stored)
    if state is None:
        return VocabRef(
            stored,
            repo_id,
            repo_names.get(repo_id, ""),
            path,
            symbol,
            path,
            symbol,
            "pending",
            "",
            False,
        )
    now = str(state.get("path") or path)
    qualified = str(state.get("qualified_name") or "")
    return VocabRef(
        stored=stored,
        repo_id=repo_id,
        repo_name=repo_names.get(repo_id, ""),
        path=now,
        # as declared while it still names the code, wherever the code moved; the index's
        # qualified name once the code was renamed, as the list's `now` shows it
        symbol=qualified
        if symbol and qualified and not names_symbol(symbol, qualified, now)
        else symbol,
        declared_path=path,
        declared_symbol=symbol,
        shown_state=str(state.get("shown_state") or "pending"),
        change_kind=str(state.get("change_kind") or ""),
        confirmed=bool(state.get("confirmed_at")),
    )


def _chars(e: VocabEntry) -> int:
    return (
        len(e.name)
        + len(e.parent)
        + len(e.inverse)
        + sum(len(a) for a in e.aliases)
        + len(e.description)
        + len(e.usage_notes)
        + sum(len(r.stored) for r in e.refs)
    )
