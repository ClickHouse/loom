"""namespace.plan_ontology and namespace.apply_ontology: what applying a `loom-ontology/1`
file or a starter vocabulary to a namespace does, term by term, and the apply that writes it
(docs/features/ontology-files.md#plan-and-apply).

A starter (`ontology_starters`) is planned as a file is, create-only, and each term it
writes records `starter:<name>@<version>` as its source.

Both parse the document (YAML under `PARSE_SLOT`, so a CI run and an admin queue rather
than collide; JSON with no slot), resolve its code refs and its base's to their stored id
form, and read every row of the namespace, as an export does, so a file exported and
applied back plans every term `same`. `ontology_plan.plan` decides each term; each row an
apply would write is then checked as a register checks it, in write order, against the
rows read updated by every row checked before it (`PlanView`), so two terms of one file
that clash refuse the later one. A refused term is a `refused` row.

An apply does the same under the scope's claim, and under the namespace's live sources
claim from the first row that sets a live binding (`_Bindings`), compares the plan with
the `expect` its preview answered, and writes every row in one insert, nothing when a term
is refused (with `on_refusal: stop`) or a conflict is unresolved. Each written term gets an
audit row, and with a `source` the scope records the version it applied
(`loom.ontology_files`), unless the apply left a term of the file out. The code-ref rows
of terms whose refs changed follow once the claim is released.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import cached_property
from types import MappingProxyType
from typing import Any, Final, NamedTuple

import pydantic
import yaml

from server.auth import authz, machines, reach
from server.code.app.repo_scope import Repository
from server.core import yaml_shape
from server.core.ch import get_client, query_step_tag, sequential_reads
from server.core.datetimes import naive_utc_now_ms, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
from server.core.principals import subject_in
from server.identity.api.models_namespace_catalog import (
    RELATION_FIELDS,
    AppliedFile,
    NamespaceRegisterOntologyInput,
)
from server.identity.api.models_ontology_files import (
    AppliedCounts,
    DocumentFormat,
    ExpectRow,
    LayerMove,
    NamespaceApplyOntologyInput,
    NamespaceApplyOntologyOutput,
    NamespacePlanOntologyInput,
    NamespacePlanOntologyOutput,
    OntologyFileInput,
    PlanField,
    PlanRefusal,
    PlanRow,
    TermRef,
)
from server.identity.api.models_ontology_inherited import NamespaceSetInheritedOntologyInput
from server.identity.app import code_refs, namespace_kinds, ontology_inherited, ontology_lease
from server.identity.app import namespace_ontology as onto
from server.identity.app.code_refs import ResolvedRef
from server.identity.app.request_scope import request_scope
from server.identity.domain import (
    ontology_consequences,
    ontology_doc,
    ontology_layers,
    ontology_plan,
    ontology_reach,
    ontology_starters,
    relations,
    type_tree,
)
from server.identity.domain.code_refs import split_stored
from server.identity.domain.ontology_doc import DocumentInvalid, FileTerm, Key, TermEntry
from server.identity.domain.ontology_layers import (
    ORG_FIELD_REFUSED,
    ORG_LAYER,
    RESERVED,
    SEED_BY_NAME,
    Layer,
    Term,
    counts_live,
    is_hidden,
    refs_live,
    served_status,
    term_of,
)
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES
from server.identity.domain.ontology_plan import Options, Planned, Refusal
from server.identity.domain.vocabulary import CODE_REFS_MAX
from server.identity.store import namespace_tune
from server.identity.store import ontology as store
from server.identity.store import ontology_files as files_store
from server.knowledge.domain.facet_counts import DeclaredField
from server.memory.domain.entity_kinds import LiveBinding
from server.observability import audit, degradations, metrics
from server.operations.base import Role
from server.settings import settings

# One YAML parse at a time per process: libyaml holds the GIL for most of a 2 MiB parse,
# so two at once would stall every other request twice as long. JSON takes no slot.
PARSE_SLOT: Final = asyncio.Semaphore(1)
# not a setting: a CI run and a dashboard preview queue this long before one is told to
# retry
PARSE_WAIT_S: Final = 2.0
# A JSON document nested past `DEPTH_MAX`, in the words yaml_shape refuses a YAML one.
_TOO_DEEP: Final = f"the document holds nesting deeper than {ontology_doc.DEPTH_MAX} levels"
# Code refs of a file resolved at once: each reads its repository's index.
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_RESOLVE_CONCURRENCY: Final = 4
# Written terms whose code-ref rows are rewritten at once, after an apply: each reads the
# term's live ref rows and writes the ones that changed.
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_REF_ROWS_CONCURRENCY: Final = 4
_EVENT: Final = "namespace.apply_ontology"
_ORG_EVENT: Final = "org.apply_ontology"
# What an apply's record of its file version moves past the stored one.
_MS: Final = timedelta(milliseconds=1)

_TEXT: Final = {
    "too_large": (
        "Not applied: the file is {size}, past the {limit} a plan reads; split it into parts "
        "of at most {limit} and apply each without prune, or each with its own base."
    ),
    "base_too_large": (
        "Not applied: the base is {size}, past the {limit} a plan reads; send as base only the "
        "earlier version's terms this file holds."
    ),
    "parse_busy": "another ontology file is being read; retry shortly",
    "no_document": "Not applied: send a document or a starter.",
    "document_or_starter": "Not applied: send document or starter, not both.",
    "starter_unknown": "Not applied: no starter vocabulary {starter}. Starters: {starters}.",
    "starter_field": (
        "Not applied: {field} is for a document; a starter only adds the terms the namespace "
        "does not hold."
    ),
    "keep_source": (
        "Not applied: keep_source keeps each term's recorded source; send it without source, "
        "commit or starter."
    ),
    "prune_create_only": (
        "Not applied: prune retires terms and create_only never changes one; send one of them."
    ),
    "scope_mismatch": "This file was exported from {scope}.",
    "first_types": (
        "{namespace} has no entity types yet: after this, extraction types entities and steers "
        "verbs, within a minute."
    ),
    "memory_facts_seed_only": (
        "Not applied: memory_facts is set only on a relation from the seed, and {name} is "
        "{namespace}'s own term."
    ),
    "unreadable": (
        "Not applied: {namespace} stores {name} in a form this server cannot read; apply the "
        "file from a server that reads it."
    ),
    "not_inherited": (
        "Not applied: {namespace} inherits no term {name} from the org; write it without "
        "{layer}: org, as {namespace}'s own term."
    ),
    "kind_not_used": (
        "Not applied: {namespace} is a tracker namespace and reads relation verbs only; apply "
        "{name} to a memory namespace."
    ),
    "relation_reserved": (
        "Not applied: {name} is a decision relation, which links read whatever {namespace} "
        "stores, so it is never hidden."
    ),
    "org_hidden_copy": (
        "Not applied: {name} is hidden at org {org}, and {namespace}'s copy is the only way "
        "it applies here; keep {name} in the file with the copy's relation fields, or as "
        "hide: seed to leave it off. An org admin shows it with org.set_inherited_ontology."
    ),
    "code_refs_max": "Not applied: {name} would hold {n} code refs{hidden}; the limit is {max}.",
    "entries_max_row": (
        "Not applied: {namespace} would hold more than {limit} live terms, the limit; retire "
        "terms first, or ask an operator to raise the limit."
    ),
    "refs_terms_max": (
        "Not applied: {n} terms of the file name code refs {namespace} does not store, past "
        "the {limit} terms a namespace holds; apply the file in parts."
    ),
    "plan_refused": (
        "Not applied: {said}; nothing was written. Resolve each conflict with take_file or "
        'keep_loom, and fix the refused terms or send on_refusal: "skip".'
    ),
    "files_unrecorded": (
        "The terms were applied; the applied version of {source} was not recorded. Run the "
        "apply again to record it: with a base or without prune it writes no term, while a "
        "prune with no base sent with the same expect is refused, and planned again it "
        "steps its seed relations again."
    ),
}
# Each relation field at its default, as a file that leaves it out states it.
_RELATION_DEFAULTS: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": [],
        "aliases": [],
    }
)


# ─── Parsing ───────────────────────────────────────────────────────────────────


async def parse(
    text: str, fmt: DocumentFormat, *, base: bool = False
) -> ontology_doc.ParsedDocument:
    """The document `text` as it states its terms. 422 `document_too_large` past
    `MAX_BYTES`, `document_invalid` with its line for anything it does not read, each with
    the `document` it refuses, `file` or `base`; 503 when another YAML parse holds the slot
    past `PARSE_WAIT_S`."""
    size = len(text.encode())
    if size > ontology_doc.MAX_BYTES:
        # in MiB, the size rounded up, so a document just past the bound never reads as it
        said = f"{math.ceil(size * 10 / 2**20) / 10:.1f} MiB"
        limit = f"{ontology_doc.MAX_BYTES // 2**20} MiB"
        raise ValidationError(
            _TEXT["base_too_large" if base else "too_large"].format(size=said, limit=limit),
            reason="document_too_large",
            document="base" if base else "file",
            size=size,
            limit=ontology_doc.MAX_BYTES,
        )
    try:
        data, lines = _json(text) if fmt == "json" else await _yaml(text)
        return ontology_doc.from_mapping(data, lines)
    except DocumentInvalid as e:
        raise invalid(e, base=base) from None


def invalid(e: DocumentInvalid, *, base: bool = False) -> ValidationError:
    """The 422 of a document fault, at its line, and the `document` that holds it, so a
    client shows the line in the base's text and not the file's."""
    place = f"the base, {e.place}" if base else e.place
    return ValidationError(
        f"Not applied: {place}: {e.text}",
        reason="document_invalid",
        document="base" if base else "file",
        line=e.line or None,
    )


def _json(text: str) -> tuple[Mapping[str, Any], dict[tuple[Any, ...], int]]:
    """The document's mapping, nested no deeper than a YAML document may be, so a document
    reads alike in both formats."""
    try:
        data = json.loads(text, object_pairs_hook=_pairs)
    except json.JSONDecodeError as e:
        why = f"the document does not load: {e.msg}"
        raise DocumentInvalid(f"line {e.lineno}", why, e.lineno) from None
    except DocumentInvalid:
        raise
    except RecursionError:
        raise DocumentInvalid("the document", _TOO_DEEP) from None
    except ValueError:  # the loader's one other refusal: an integer past Python's digit limit
        why = "the document does not load: a number has too many digits"
        raise DocumentInvalid("the document", why) from None
    if not isinstance(data, dict):
        raise DocumentInvalid("the document", "the document holds no mapping at its root")
    if _nests_past(data, ontology_doc.DEPTH_MAX):
        raise DocumentInvalid("the document", _TOO_DEEP)
    return data, {}


def _nests_past(data: dict[str, Any], depth_max: int) -> bool:
    """Whether `data`, a mapping at depth 1, holds a list or a mapping deeper than
    `depth_max`, read one level at a time so each value is visited once."""
    level: list[Any] = [data]
    for _ in range(depth_max):
        level = [
            v
            for c in level
            for v in (c.values() if isinstance(c, dict) else c)
            if isinstance(v, dict | list)
        ]
    return bool(level)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise DocumentInvalid("the document", f"the key {key} is written twice in one mapping")
        out[key] = value
    return out


async def _yaml(text: str) -> tuple[Mapping[str, Any], dict[tuple[Any, ...], int]]:
    try:
        await asyncio.wait_for(PARSE_SLOT.acquire(), PARSE_WAIT_S)
    except TimeoutError:
        raise OverloadedError(_TEXT["parse_busy"], reason="parse_busy", retry_after_s=2) from None
    parsing = asyncio.ensure_future(
        asyncio.to_thread(
            yaml_shape.load_mapping,
            text,
            max_depth=ontology_doc.DEPTH_MAX,
            loader=yaml.CSafeLoader,
            what="the document",
        )
    )
    # Released when the thread's parse ends, not when this request stops waiting: the
    # shield keeps a cancelled request from ending the task while its thread still parses.
    parsing.add_done_callback(lambda _: PARSE_SLOT.release())
    try:
        root, data = await asyncio.shield(parsing)
    except yaml_shape.YamlShapeError as e:
        raise DocumentInvalid(f"line {e.line + 1}", e.rule, e.line + 1) from None
    except yaml_shape.YamlLoadError as e:
        line = e.line + 1 if e.line is not None else 0
        raise DocumentInvalid(f"line {line}" if line else "the document", e.refusal, line) from None
    return data, _lines(root)


def _lines(root: yaml.MappingNode) -> dict[tuple[Any, ...], int]:
    """The 1-based line of each term, by `(index,)`, and of each of its keys."""
    out: dict[tuple[Any, ...], int] = {}
    for key, value in root.value:
        if key.value != "terms" or not isinstance(value, yaml.SequenceNode):
            continue
        for i, item in enumerate(value.value):
            out[(i,)] = item.start_mark.line + 1
            if isinstance(item, yaml.MappingNode):
                for k, _ in item.value:
                    out[(i, k.value)] = k.start_mark.line + 1
    return out


# ─── A file's terms as rows ────────────────────────────────────────────────────


def register_input(
    org: str,
    namespace: str,
    entry: TermEntry | FileTerm,
    values: Mapping[str, Any],
    refs: list[str] | None,
) -> NamespaceRegisterOntologyInput:
    """The register that stores the term as `values` state it: every field the kind takes
    sent, a field left out at its default, so the row holds the file's term whole. A seed
    relation's description equal to the seed's is sent empty, as a register stores it."""
    kind, name = entry.kind, entry.name
    status = _stored_status(entry)
    sent: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "kind": kind,
        "name": name,
        "status": served_status(status, seed=entry.layer != "own"),
        "description": values.get("description", ""),
        "usage_notes": values.get("usage_notes", ""),
        "cardinality": values.get("cardinality", ""),
        "code_refs": refs,
    }
    seed = SEED_BY_NAME.get(name) if kind == "relation_verb" else None
    if seed is not None and sent["description"] == seed.description:
        sent["description"] = ""
    # Fields the kind does not take are sent when the term sets them, so the register's
    # shape check refuses them.
    sent.update({k: values[k] for k in (*RELATION_FIELDS, "transitive", "derived") if k in values})
    if kind == "relation_verb":
        sent["transitive"] = values.get("transitive", False)
        if "derived" not in values:
            sent.update({k: values.get(k, v) for k, v in _RELATION_DEFAULTS.items()})
    else:
        sent.update({k: values[k] for k in ("entity", "parent_type") if k in values})
    if kind == "entity_type":
        sent.update(
            aliases=values.get("aliases", []),
            entity=values.get("entity"),
            parent_type=values.get("parent_type", ""),
        )
    return NamespaceRegisterOntologyInput.model_validate(sent)


def _stored_status(entry: TermEntry | FileTerm) -> str:
    if isinstance(entry, TermEntry):
        return entry.stored_status()
    return TermEntry(
        entry.kind,
        entry.name,
        entry.layer,
        entry.layer_of,
        entry.status,
        entry.memory_facts,
        entry.values,
    ).stored_status()


def _model_fault(term: FileTerm, e: pydantic.ValidationError) -> DocumentInvalid:
    """A field value the register's model refuses, worded as a document fault."""
    first = e.errors()[0]
    loc = [str(x) for x in first["loc"]]
    field = loc[0] if loc else ""
    path = field + "".join(f"[{x}]" if x.isdigit() else f".{x}" for x in loc[1:])
    got = ontology_doc.type_word(first.get("input"))
    said = {
        "string_type": f"must be text, got {got}",
        "list_type": f"must be a list, got {got}",
        "bool_type": f"must be true or false, got {got}",
        "bool_parsing": f"must be true or false, got {got}",
        "dict_type": f"must be a mapping, got {got}",
        "model_type": f"must be a mapping, got {got}",
    }.get(first["type"])
    if said is None:
        msg = str(first["msg"])
        said = msg[:1].lower() + msg[1:]
    if field in ("aliases", "inverse") and first["type"] == "string_type":
        said = f"must be a name, got {got}"
    return term.fault(f"{path} {said}", field)


def file_entry(
    org: str, namespace: str, term: FileTerm, ids: Mapping[str, str]
) -> tuple[TermEntry, list[str]]:
    """The entry a file's term states, as Loom would store it, its code refs in id form by
    `ids` (display form → id form), and the refs `ids` does not hold, which the caller
    resolves. DocumentInvalid for a value a register refuses the shape of, the code refs'
    included."""
    try:
        inp = register_input(org, namespace, term, term.values, term.values.get("code_refs"))
    except pydantic.ValidationError as e:
        raise _model_fault(term, e) from None
    texts = inp.code_refs or []
    try:
        row = onto.stated_row(inp, _stored_status(term), [ids[t] for t in texts if t in ids])
    except ValidationError as e:
        raise term.fault(applied_text(e.message), e.extra.get("field") or None) from None
    if term.layer_of == "org":
        # a row over an org term reads by the org's row, which the file does not hold
        entry = ontology_doc.stated_entry(row, row["code_refs"], term.layer, term.status)
    else:
        read = ontology_doc.entry_of(row, row["code_refs"])
        if read is None:  # every value the model takes forms a row this build reads
            raise term.fault("the term does not form a row this server reads")
        entry = read
    if term.layer == "follow" and entry.layer == "copy_of":
        raise term.fault(
            "follow: seed sets no relation field of its own; write copy_of: seed to keep a copy",
            "follow",
        )
    entry = replace(entry, meta_sha256=term.meta_sha256, line=term.line)
    return entry, [t for t in texts if t not in ids]


def applied_text(message: str) -> str:
    """A register's refusal as an apply's: "Not registered: …" reads "Not applied: …"."""
    for head in ("Not registered: ", "Not saved: ", "Not changed: "):
        if message.startswith(head):
            return "Not applied: " + message[len(head) :]
    return message if message.startswith("Not applied") else f"Not applied: {message}"


def _refusal(e: ValidationError, field: str = "") -> Refusal:
    extra = e.extra
    return Refusal(
        str(extra.get("reason") or "refused"),
        str(extra.get("field") or field),
        applied_text(e.message),
    )


def _row_refusal(e: ValidationError, scope: str) -> Refusal:
    """A register check's refusal of a planned row. A row past the scope's live terms
    names the limit the rows before it reach, not the setting the register's text names:
    the CLI and the dashboard word that refusal from its count, which a row's refusal does
    not carry, so they show this text as it is. `scope` names the scope (`scope_words`)."""
    if e.extra.get("reason") != "ontology_entries_max":
        return _refusal(e)
    text = _TEXT["entries_max_row"].format(namespace=scope, limit=f"{e.extra['limit']:,}")
    return Refusal("ontology_entries_max", "", text)


async def resolve_refs(
    org: str, texts: Mapping[Key, Sequence[str]], defaults: Sequence[Repository]
) -> tuple[dict[str, ResolvedRef], dict[Key, Refusal]]:
    """Each term's code refs resolved, by text, in the index of a repository the caller
    reads, a ref that names none in `defaults` (`code_refs.ref_defaults`); a term is
    refused at its first ref that does not resolve. Each text is resolved once however
    many terms list it, by `_RESOLVE_CONCURRENCY` workers, so a file holds that many reads
    in flight."""
    distinct = list(dict.fromkeys(t for listed in texts.values() for t in listed))
    answers: dict[str, ResolvedRef | ValidationError] = {}
    pending = iter(distinct)

    async def worker() -> None:
        for text in pending:  # one iterator shared by the workers: each text is taken once
            try:
                answers[text] = await code_refs.resolve_ref(org, text, defaults)
            except ValidationError as e:
                answers[text] = e

    workers = [asyncio.ensure_future(worker()) for _ in range(_RESOLVE_CONCURRENCY)]
    try:
        await asyncio.gather(*workers)
    finally:  # a worker's failure fails the plan: the others stop reading
        for w in workers:
            w.cancel()
    resolved = {t: a for t, a in answers.items() if not isinstance(a, ValidationError)}
    refused: dict[Key, Refusal] = {}
    for key, listed in texts.items():
        first = next((a for t in listed if isinstance(a := answers[t], ValidationError)), None)
        if first is not None:
            refused[key] = _refusal(first, "code_refs")
    return resolved, refused


# ─── The plan ──────────────────────────────────────────────────────────────────


class PlanView(onto.LayersView):
    """The rows read for an apply, each row checked before taking the place of the stored
    one: what the next row of the plan is checked against. The merged terms, the words
    held, the relations' spellings, the live counts and the live types follow each row in
    place, rather than fold every row again per row, which would make a plan quadratic in
    the terms it writes."""

    @cached_property
    def at(self) -> dict[Key, int]:
        """Each row's place in `rows`."""
        return {(r["kind"], r["name"]): i for i, r in enumerate(self.rows)}

    @cached_property
    def by_key(self) -> dict[Key, Term]:
        """The merged terms by key, in a map of the view's own that `put` writes each term
        into: what `terms` reads."""
        return dict(self._merged().by_key)

    @cached_property
    def terms(self) -> ontology_layers.Terms:
        """The merged terms, over `by_key`, with the relation rows this build cannot read,
        as `ontology_layers.merge` names them. A put never changes those: a plan refuses a
        term whose stored row this build cannot read, and writes only rows it can."""
        unreadable = tuple(
            t.name for t in self.by_key.values() if t.kind == "relation_verb" and t.relation is None
        )
        return ontology_layers.Terms(MappingProxyType(self.by_key), unreadable)

    @cached_property
    def own_words(self) -> ontology_layers.OwnWords:
        """The spellings the namespace holds as its own, which shadow an inherited term's
        (`ontology_layers.place`)."""
        return ontology_layers.own_spellings(self.by_key.values())

    def put(self, row: dict[str, Any]) -> None:
        key = (row["kind"], row["name"])
        # the terms first, before `rows` changes: over a base, `_merged` reads the rows
        by_key, term = self.by_key, term_of(row, self.org.get(key))
        at = self.at.get(key)
        old = None if at is None else self.rows[at]
        if at is None:
            self.at[key] = len(self.rows)
            self.rows.append(row)
        else:
            self.rows[at] = row
        if (live := self.__dict__.get("live")) is not None:
            was_live = old is not None and counts_live(old["status"])
            live[row["kind"]] += int(counts_live(row["status"])) - int(was_live)
        for name in ("memory_fact_defs", "defs"):
            self.__dict__.pop(name, None)
        if self.base is not None and self.base.org_base is not None:
            # a namespace's spellings shadow the org's: the put moves what they take
            placed = ontology_layers.place(
                by_key, self.base.org_base, self.own_words, self._row, key, term
            )
        else:
            # no org term to shadow: a scope with no org rows, or the org layer's own
            assert not self.org  # a namespace's view over the org's rows has their base
            placed, by_key[key] = [(key, by_key.get(key), term)], term
            self.__dict__.pop("own_words", None)
        for k, was, now in placed:
            self._move_type(k, now)
            self._move_words(k, now)
            if k[0] == "relation_verb":
                self._move_relation(k[1], was, now)

    def _row(self, key: Key) -> dict[str, Any] | None:
        """The scope's row of the key, none when it stores none."""
        at = self.at.get(key)
        return None if at is None else self.rows[at]

    def _move_type(self, key: Key, term: Term) -> None:
        """An entity type leaves the live types and the parent types' children, and enters
        them again as the term now has it."""
        types = self.__dict__.get("live_types") if key[0] == "entity_type" else None
        if types is None:
            return
        children = self.__dict__.get("type_children")
        gone, now = types.pop(key[1], None), onto.term_type(term)
        if gone is not None and gone.parent and children is not None:
            children[gone.parent].discard(gone.name)
        if now is not None:
            types[now.name] = now
            if children is not None and now.parent:
                children.setdefault(now.parent, set()).add(now.name)

    def _move_words(self, key: Key, term: Term) -> None:
        """The term's old words leave the word index and its new ones enter it."""
        words: dict[Key, onto.HolderWords] | None = self.__dict__.get("holder_words")
        if words is None:
            return
        held = self.__dict__.get("words_held")
        if (had := words.pop(key, None)) is not None and held is not None:
            held.remove(key, had)
        if (holder := onto.holder_row(term)) is not None:
            words[key] = onto.holder_words(holder)
            if held is not None:
                held.add(key, words[key])

    def _move_relation(self, name: str, was: Term | None, now: Term) -> None:
        """The relation's old spellings leave the indexes its definition checks read and its
        new ones enter them: the forms memory facts claim, and what the registry serves
        under its name (`relations.served_entry`)."""
        claims = self.__dict__.get("spelling_claims")
        if claims is not None:
            if was is not None and (gone := ontology_layers.memory_fact_def(was)) is not None:
                claims.remove(gone)
            if (claimed := ontology_layers.memory_fact_def(now)) is not None:
                claims.add(claimed)
        spelled = self.__dict__.get("spelled_by")
        if spelled is not None:
            if (served := relations.served_entry(name, _read_def(was))) is not None:
                spelled.remove(served)
            if (served := relations.served_entry(name, _read_def(now))) is not None:
                spelled.add(served)

    @cached_property
    def defs(self) -> list[relations.RelationDef]:
        """The relation rows this build reads, from the merged terms."""
        return [d for t in self.terms.by_key.values() if (d := _read_def(t)) is not None]


def _read_def(t: Term | None) -> relations.RelationDef | None:
    """The relation of a term's stored row this build reads (`PlanView.defs`); None for a
    row of another kind or one it cannot read, and for no row."""
    if t is None or t.row is None or t.kind != "relation_verb":
        return None
    return t.relation


@dataclass(frozen=True, slots=True)
class _Write:
    planned: Planned
    stored: dict[str, Any] | None
    row: dict[str, Any]
    refs: onto.Refs


class _Rows(NamedTuple):
    """The scope's rows, and the org layer's by key where the scope inherits them
    (`namespace_ontology.scope_rows`)."""

    own: list[dict[str, Any]]
    org: dict[Key, Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class _Plan:
    rows: list[Planned]
    stored: dict[Key, dict[str, Any]]
    org: Mapping[Key, Mapping[str, Any]]
    writes: list[_Write]
    refs: onto.RefView
    shown: dict[str, str]  # id form → display form of every ref the plan names
    types_accepted: int
    scope_mismatch: str | None
    opts: Options


@dataclass(frozen=True, slots=True)
class _Read:
    """What a plan reads before the scope's claim: the file, its base, their code refs and
    the facet fields a derived rule may project."""

    file: ontology_doc.ParsedDocument
    base: ontology_doc.ParsedDocument | None
    # the facet fields the namespace's sources declare (`onto.declared_facets`), read when
    # the file states a derived rule that projects one; None when not read
    declared: Mapping[str, DeclaredField] | None
    resolved: dict[str, ResolvedRef] = field(default_factory=dict)
    refused: dict[Key, Refusal] = field(default_factory=dict)
    # text → id form, from its repository alone (`code_refs.stored_forms`), of each ref
    # either document writes otherwise than a stored ref's display form; '' for one that
    # does not parse or names no repository the caller reads, which stays text
    forms: dict[str, str] = field(default_factory=dict)
    # the repositories a ref that names none is read in (`code_refs.ref_defaults`)
    defaults: list[Repository] = field(default_factory=list)
    # the namespace's rows and the org layer's, read for the refs it already stores; None
    # when neither the file nor its base names a code ref
    rows: _Rows | None = None


@dataclass(slots=True)
class _Bindings:
    """The check of each live binding a row sets or changes, as a register runs it
    (`namespace_ontology.check_binding`), decided at the first such row. An apply takes
    the namespace's live sources claim into `claim` there and holds it through its insert,
    as a register holds it. A plan writes nothing and takes no claim: it checks only for a
    caller who administers the namespace, under no audience that narrows the read (an
    audience reads as a viewer at most), since the check names operations an audience
    hides from a reader, and leaves the rest to the apply."""

    org: str
    namespace: str
    claim: AsyncExitStack | None = None
    checks: bool | None = None  # None until the first binding

    async def check(self, kind: str, binding: LiveBinding) -> None:
        if self.checks is None:
            self.checks = await self._first()
        if self.checks:
            await onto.check_binding(self.org, self.namespace, kind, binding)

    async def _first(self) -> bool:
        if self.claim is None:
            return not reach.narrowed() and await authz.row_in_scope(
                self.org, self.namespace, Role.ADMIN, hides_answer=False
            )
        await self.claim.enter_async_context(onto.live_sources_claim(self.org, self.namespace))
        return True


def _check_input[I: OntologyFileInput](input: I) -> I:
    """The input as it is planned: 422 `document_invalid` for fields that do not go
    together, `starter_unknown` for a starter Loom does not ship; a starter is planned
    create-only, and named as `name@version` from here on."""
    if input.document is None and input.starter is None:
        raise ValidationError(_TEXT["no_document"], reason="document_invalid", field="document")
    if input.document is not None and input.starter is not None:
        text = _TEXT["document_or_starter"]
        raise ValidationError(text, reason="document_invalid", field="starter")
    if input.keep_source and (input.source, input.commit, input.starter) != (None, None, None):
        raise ValidationError(_TEXT["keep_source"], reason="document_invalid", field="keep_source")
    if input.starter is not None:
        starter = ontology_starters.label(*_starter(input))
        sent = [f for f in ("base", "source", "commit") if getattr(input, f) is not None]
        if sent or input.prune:
            field = sent[0] if sent else "prune"
            text = _TEXT["starter_field"].format(field=field)
            raise ValidationError(text, reason="document_invalid", field=field)
        return input.model_copy(update={"mode": "create_only", "starter": starter})
    if input.prune and input.mode == "create_only":
        raise ValidationError(_TEXT["prune_create_only"], reason="document_invalid", field="prune")
    return input


def _starter(input: OntologyFileInput) -> tuple[str, int]:
    """The starter and version `input.starter` names; 422 `starter_unknown` for one Loom
    does not ship."""
    named = ontology_starters.resolve(input.starter or "")
    if named is None:
        names = ", ".join(ontology_starters.STARTERS)
        text = _TEXT["starter_unknown"].format(starter=input.starter, starters=names)
        raise ValidationError(text, reason="starter_unknown", field="starter")
    return named


async def _read(input: OntologyFileInput) -> _Read:
    """Parse the file and its base, read the facet fields when the file states a derived
    rule that projects one, as a register reads them before the scope's claim, and, when
    either document names code refs, read the namespace's rows and resolve the refs they
    do not already store. A starter's document is Loom's, parsed once per process: it
    states no base, code ref or derived rule."""
    if input.starter is not None:
        return _Read(ontology_starters.document(*_starter(input)), None, None)
    assert input.document is not None  # `_check_input`: a document or a starter
    file = await parse(input.document, input.format)
    _check_ref_counts(file)
    if input.namespace == ORG_LAYER:
        _refuse_org_fields(file)
    base = None
    if input.base is not None:
        base = await parse(input.base, input.format, base=True)
        _check_ref_counts(base, base=True)
    declared = None
    if any(_projects(term.values) for term in file.terms.values()):
        declared = await onto.declared_facets(input.org, input.namespace)
    read = _Read(file, base, declared)
    texts = [t for doc in (file, base) for listed in _ref_texts(doc).values() for t in listed]
    if not texts:
        return read
    rows = await _rows(input.org, input.namespace)
    refs = [r for row in rows.own for r in row.get("code_refs") or ()]
    view = await onto.ref_view(input.org, refs)
    defaults = await code_refs.ref_defaults(input.org, input.namespace, texts)
    read = replace(read, rows=rows, defaults=defaults)
    return await _resolve_unknown(input, read, _display_ids(rows.own, view))


def _projects(fields: Mapping[str, Any]) -> bool:
    """Whether a term's fields state a derived rule that projects a facet field."""
    derived = fields.get("derived")
    return isinstance(derived, Mapping) and bool(derived.get("project"))


def _check_ref_counts(doc: ontology_doc.ParsedDocument, *, base: bool = False) -> None:
    """422 `document_invalid` at a term that lists more code refs than a register takes,
    before any ref is resolved: each costs reads of its repository's index."""
    for term in doc.terms.values():
        refs = term.values.get("code_refs")
        if isinstance(refs, list) and len(refs) > CODE_REFS_MAX:
            text = f"code_refs lists {len(refs)} refs; a term holds at most {CODE_REFS_MAX}"
            raise invalid(term.fault(text, "code_refs"), base=base)


def _refuse_org_fields(doc: ontology_doc.ParsedDocument) -> None:
    """422 `org_field_not_allowed` at the first org term that sets code refs or an entity
    spec, at its line."""
    for term in doc.terms.values():
        for key, text in ORG_FIELD_REFUSED.items():
            if term.values.get(key):
                e = term.fault(text.format(name=term.name), key)
                raise ValidationError(
                    f"Not applied: {e.place}: {e.text}",
                    reason="org_field_not_allowed",
                    field=key,
                    line=e.line or None,
                )


def _ref_texts(doc: ontology_doc.ParsedDocument | None) -> dict[Key, list[str]]:
    """Each term's code refs as the document writes them, for the terms that set any; a ref
    that is not text is left to `file_entry`, which refuses it."""
    if doc is None:
        return {}
    return {
        key: texts
        for key, term in doc.terms.items()
        if isinstance(refs := term.values.get("code_refs"), list)
        and (texts := [t for t in refs if isinstance(t, str)])
    }


async def _resolve_unknown(
    input: OntologyFileInput, read: _Read, known: Mapping[str, str]
) -> _Read:
    """`read` with the code refs `known` (display form → id form of the stored refs) does
    not name: each takes its id form from its repository alone (`code_refs.stored_forms`),
    with no index read, and a file's ref whose id form no stored ref has is resolved in the
    index, or its term refused, a term an earlier resolution refused not tried again. A
    ref Loom stores is so never read in the index, whatever form the file writes it in,
    and a term keeps it after its code moved; a base's refs are only compared, so one the
    base writes at a place the code no longer holds still matches the stored ref it names.
    422 `ontology_entries_max`, before any index read, when more terms of the file name
    refs Loom does not store than a namespace holds: a file Loom could not hold whole costs
    no more reads than one it could."""
    file = _ref_texts(read.file)
    listed = (t for doc in (file, _ref_texts(read.base)) for texts in doc.values() for t in texts)
    new = [t for t in dict.fromkeys(listed) if t not in known and t not in read.forms]
    if new:
        forms = await code_refs.stored_forms(input.org, new, read.defaults)
        read = replace(read, forms={**read.forms, **forms})
    stored = set(known.values())
    # the texts that name no ref Loom stores and that no earlier read resolved
    unstored = {
        t
        for t, form in read.forms.items()
        if form not in stored and t not in known and t not in read.resolved
    }
    unknown = {
        key: missing
        for key, texts in file.items()
        if key not in read.refused and (missing := [t for t in texts if t in unstored])
    }
    if not unknown:
        return read
    _check_refs_terms(input, len(unknown))
    resolved, refused = await resolve_refs(input.org, unknown, read.defaults)
    return replace(
        read, resolved={**read.resolved, **resolved}, refused={**refused, **read.refused}
    )


def _check_refs_terms(input: OntologyFileInput, n: int) -> None:
    """422 `ontology_entries_max` when `n` terms of the file name refs to resolve, past the
    terms a namespace holds."""
    limit = settings.namespace_ontology_entries_max
    if n <= limit:
        return
    scope = onto.scope_words(input.org, input.namespace)
    text = _TEXT["refs_terms_max"].format(n=f"{n:,}", namespace=scope, limit=f"{limit:,}")
    raise ValidationError(
        text, reason="ontology_entries_max", field="code_refs", count=n, limit=limit
    )


def _inherited_org_terms(
    input: OntologyFileInput, rows: _Rows, stored: Mapping[Key, Any], base: onto.LayersView | None
) -> frozenset[Key]:
    """Under `create_only`, the org's own terms the scope inherits and holds no row of: an
    org term the org holds accepted or pending whose name no spelling of the scope's own
    shadows (`ontology_layers._shadow`). A seed relation the org layer sets is the seed's
    term, which a file's `follow: seed` entry writes over as it does with no org row."""
    if input.mode != "create_only":
        return frozenset()
    keys = [
        key
        for key, row in rows.org.items()
        if key not in stored
        and _inherited(row)
        and not (key[0] == "relation_verb" and key[1] in SEED_BY_NAME)
    ]
    if not keys:
        return frozenset()
    terms = onto.LayersView(rows.own, org=rows.org, layer=_layer(input), base=base).terms.by_key
    return frozenset(key for key in keys if (t := terms.get(key)) is not None and not t.excluded)


async def _rows(org: str, namespace: str) -> _Rows:
    with sequential_reads(), query_step_tag("ontology.layers"):
        return _Rows(*await onto.scope_rows(org, namespace))


def _display_ids(rows: Iterable[Mapping[str, Any]], view: onto.RefView) -> dict[str, str]:
    """Display form → id form of every stored ref the caller reads."""
    out: dict[str, str] = {}
    for row in rows:
        names, readable = onto.shown_refs(row.get("code_refs") or (), view)
        out.update(zip(names, readable, strict=True))
    return out


async def _plan(
    input: OntologyFileInput,
    read: _Read,
    actor: str,
    *,
    expect: Mapping[Key, str] | None = None,
    fresh: bool = False,
    claim: AsyncExitStack | None = None,
) -> _Plan:
    """The plan over the rows `read` holds, or, `fresh` or none read, over the rows read
    now: an apply's, under the scope's claim, with `claim` to hold the live sources claim
    in (`_Bindings`). A file's code ref neither those rows nor `read` resolves (a stored
    ref removed since `read` ran) is resolved here."""
    org, ns = input.org, input.namespace
    rows = read.rows if read.rows is not None and not fresh else await _rows(org, ns)
    view = await onto.ref_view(org, [r for row in rows.own for r in row.get("code_refs") or ()])
    known = _display_ids(rows.own, view)
    read = await _resolve_unknown(input, read, known)
    stored_ids = set(known.values())
    written = {t for texts in _ref_texts(read.file).values() for t in texts}
    # a later map wins `shown`: a ref is shown as the file writes it, else as Loom shows it,
    # and in the base's text only when neither names it; a file's ref takes the id form of
    # its text only when Loom stores that ref, else once the index resolved it
    ids = {
        **{t: form for t, form in read.forms.items() if form and t not in written},
        **known,
        **{t: form for t, form in read.forms.items() if t in written and form in stored_ids},
        **{text: ref.stored for text, ref in read.resolved.items()},
    }
    shown = {v: k for k, v in ids.items()}
    stored: dict[Key, dict[str, Any]] = {}
    loom: dict[Key, TermEntry] = {}
    unreadable: set[Key] = set()
    for row in rows.own:
        key = (str(row["kind"]), str(row["name"]))
        stored[key] = row
        readable = onto.shown_refs(row.get("code_refs") or (), view)[1]
        entry = ontology_doc.entry_of(row, readable, rows.org.get(key))
        if entry is None:
            unreadable.add(key)
        else:
            loom[key] = entry
    file = {k: _entry(org, ns, t, ids) for k, t in read.file.terms.items()}
    base = None
    if read.base is not None:
        base = {k: _entry(org, ns, t, ids, base=True) for k, t in read.base.terms.items()}
    mismatch = None
    if read.file.scope is not None and read.file.scope != (org, ns):
        from_org, from_ns = read.file.scope
        from_scope = f"org {from_org}" if from_ns == ORG_LAYER else f"{from_org}/{from_ns}"
        mismatch = _TEXT["scope_mismatch"].format(scope=from_scope)
    layers = await onto.base_of(org, rows.own, rows.org, layer=_layer(input))
    opts = Options(
        mode=input.mode,
        prune=input.prune,
        take_file=frozenset((t.kind, t.name) for t in input.take_file),
        keep_loom=frozenset((t.kind, t.name) for t in input.keep_loom),
        only=None if input.only is None else frozenset((t.kind, t.name) for t in input.only),
        retarget=input.retarget,
        scope_mismatch=mismatch is not None,
        inherited=_inherited_org_terms(input, rows, stored, layers),
    )
    planned = ontology_plan.plan(base, loom, file, opts)
    planned = _created_status(planned, input.status, loom)
    refused = {**read.refused, **await _refusals(input, read, planned, unreadable, rows.org)}
    planned = [
        _refused(p, refused[p.key]) if p.key in refused and p.action != "untouched" else p
        for p in planned
    ]
    planned = ontology_plan.apply_expect(planned, expect)
    working = _working(input, planned, rows, layers)
    # counted before the first row is checked over the view, whose terms lay the scope's
    # rows on the shared base rather than merge every org row again
    types_accepted = sum(1 for _ in working.terms.accepted("entity_type"))
    bindings = _Bindings(org, ns, claim)
    writes, planned = await _checked(input, planned, working, stored, view, read, actor, bindings)
    return _Plan(planned, stored, rows.org, writes, view, shown, types_accepted, mismatch, opts)


def _entry(
    org: str, ns: str, term: FileTerm, ids: Mapping[str, str], *, base: bool = False
) -> TermEntry:
    """A file's term as an entry; a base's code refs that do not parse or name no
    repository the caller reads stay as text, which only ever compares unequal."""
    try:
        entry, unknown = file_entry(org, ns, term, ids)
    except DocumentInvalid as e:
        raise invalid(e, base=base) from None
    if unknown and base:
        refs = sorted({*entry.fields.get("code_refs", ()), *unknown})
        entry = replace(entry, fields={**entry.fields, "code_refs": refs})
    return entry


def _created_status(
    planned: list[Planned], status: str, loom: Mapping[Key, TermEntry]
) -> list[Planned]:
    """`status: pending` creates every own term pending; a follow of a seed relation keeps
    the state its entry states."""
    if status != "pending":
        return planned
    out = []
    for p in planned:
        if p.action == "add" and p.result is not None and p.result.layer == "own":
            if p.result.status == "accepted":
                result = replace(p.result, status="pending")
                p = replace(p, result=result)
        out.append(p)
    return out


def _inherited(org_row: Mapping[str, Any] | None) -> bool:
    return org_row is not None and onto.inherited_org_term(org_row)


def _refused(p: Planned, why: Refusal) -> Planned:
    return replace(p, action="refused", refusal=why, result=p.result or p.file)


async def _refusals(
    input: OntologyFileInput,
    read: _Read,
    planned: Sequence[Planned],
    unreadable: set[Key],
    org_rows: Mapping[Key, Mapping[str, Any]],
) -> dict[Key, Refusal]:
    """The terms a plan refuses before any check of their rows: memory-facts use stated on
    an own term, a follow, copy or hide of an org term the scope does not inherit (none,
    retired, or a scope that inherits no org layer) that the plan writes, a row this build
    cannot read, and in a tracker namespace any entity type or attribute it would change."""
    org, ns = input.org, input.namespace
    scope = onto.scope_words(org, ns)
    out: dict[Key, Refusal] = {}
    writing = {p.key for p in planned if p.action not in ontology_plan.UNWRITTEN}
    for key, term in read.file.terms.items():
        if term.layer == "own" and term.memory_facts is not None:
            text = _TEXT["memory_facts_seed_only"].format(name=term.name, namespace=scope)
            out[key] = Refusal("memory_facts_seed_only", "memory_facts", text)
        org_row = org_rows.get(key)
        if term.layer_of == "org" and key in writing and not _inherited(org_row):
            text = _TEXT["not_inherited"].format(layer=term.layer, namespace=scope, name=term.name)
            out[key] = Refusal("not_inherited", term.layer, text)
    for key in unreadable & set(read.file.terms):
        out[key] = Refusal(
            "unreadable", "name", _TEXT["unreadable"].format(name=key[1], namespace=scope)
        )
    changing = [
        p
        for p in planned
        if p.key[0] != "relation_verb" and p.action not in ontology_plan.UNWRITTEN
    ]
    if changing and (await namespace_kinds.kind_map(org)).get(ns) in ("tracker", "qa"):
        for p in changing:
            text = _TEXT["kind_not_used"].format(namespace=ns, name=p.key[1])
            out.setdefault(p.key, Refusal("kind_not_used", "kind", text))
    return out


def _layer(input: OntologyFileInput) -> Layer:
    return "org" if input.namespace == ORG_LAYER else "namespace"


def _working(
    input: OntologyFileInput, planned: Sequence[Planned], rows: _Rows, base: onto.LayersView | None
) -> PlanView:
    """The view a plan's rows are checked over (`_checked`): the rows read, laid on the
    shared view of the org layer's (`base`, `onto.base_of`), with the entity types the
    plan adds."""
    added = frozenset(
        p.key[1] for p in planned if p.key[0] == "entity_type" and p.action == "add" and p.writes
    )
    return PlanView(
        [dict(r) for r in rows.own], types_added=added, org=rows.org, layer=_layer(input), base=base
    )


async def _checked(
    input: OntologyFileInput,
    planned: list[Planned],
    working: PlanView,
    stored: Mapping[Key, dict[str, Any]],
    view: onto.RefView,
    read: _Read,
    actor: str,
    bindings: _Bindings,
) -> tuple[list[_Write], list[Planned]]:
    """Each row the plan writes, built and checked as a register would, in write order,
    over the rows read (`working`) with every row checked before it; one a check refuses
    becomes a refused row. The facet fields a rule may project are read once for every
    row: here only for a rule Loom holds that the file does not state (`_read`)."""
    label = _source_label(input)
    writes: list[_Write] = []
    refused: dict[Key, Refusal] = {}
    ordered = ontology_plan.write_order(planned)
    if read.declared is None and any(
        p.result is not None and _projects(p.result.fields) for p in ordered
    ):
        read = replace(read, declared=await onto.declared_facets(input.org, input.namespace))
    for p in ordered:
        held = stored.get(p.key)
        try:
            write = await _write(input, p, held, working, view, read, actor, label, bindings)
        except ValidationError as e:
            refused[p.key] = _row_refusal(e, onto.scope_words(input.org, input.namespace))
            continue
        working.put(write.row)
        writes.append(write)
    return writes, [_refused(p, refused[p.key]) if p.key in refused else p for p in planned]


def _source_label(input: OntologyFileInput) -> str | None:
    """The `source` each written row records: `starter:<name>@<version>` for a starter,
    `file:<source>[@<commit>]`, `file:` for a file sent with no source (a commit alone goes
    to the audit), or None to keep each row's own (`keep_source`)."""
    if input.keep_source:
        return None
    if input.starter is not None:
        return ontology_starters.SOURCE_PREFIX + input.starter
    if input.source is None:
        return "file:"
    label = f"file:{input.source}"
    return f"{label}@{input.commit}" if input.commit else label


async def _write(
    input: OntologyFileInput,
    p: Planned,
    stored: dict[str, Any] | None,
    working: PlanView,
    view: onto.RefView,
    read: _Read,
    actor: str,
    label: str | None,
    bindings: _Bindings,
) -> _Write:
    org, ns = input.org, input.namespace
    result = p.result
    assert result is not None
    sent = [str(r) for r in result.fields.get("code_refs", ())]
    before = list((stored or {}).get("code_refs") or ())
    hidden = [r for r in before if split_stored(r)[0] not in view.readable]
    final = list(dict.fromkeys([*sent, *hidden]))
    if len(final) > CODE_REFS_MAX:
        clause = f", {len(hidden)} of them in repositories you cannot read" if hidden else ""
        text = _TEXT["code_refs_max"].format(
            name=p.key[1], n=len(final), hidden=clause, max=CODE_REFS_MAX
        )
        raise ValidationError(text, reason="code_refs_max", field="code_refs")
    values = {k: v for k, v in result.fields.items() if k != "code_refs"}
    # under the org layer, above which is only the seed's default, a follow is `unused`
    status = ontology_layers.at_layer(result.stored_status(), working.layer)
    # the org's row of an org term the row follows, hidden or not; a copy stores its own
    # fields, as an own term does
    followed = None
    if result.layer_of == "org" and status in ("follows", "tombstoned_follows"):
        followed = working.org_row(*p.key)
    if followed is not None:
        values = _followed(followed, values)
    try:
        inp = register_input(org, ns, result, values, None)
    except pydantic.ValidationError as e:
        first = e.errors()[0]
        field = str(first["loc"][0]) if first["loc"] else ""
        text = f"Not applied: {p.key[1]}'s {field} is one a register refuses: {first['msg']}."
        raise ValidationError(text, reason="field_invalid", field=field) from None
    declared = read.declared or {}
    if followed is not None:
        row = onto.checked_follow_row(
            inp, status, stored, working, followed, final, actor, declared
        )
    else:
        row = onto.checked_row(inp, status, stored, working, final, actor, declared)
    row["source"] = str((stored or {}).get("source") or "") if label is None else label
    _check_seed_move(input, p, stored, row, working)
    # checked last, as a register checks it
    if (binding := onto.binding_set(inp, stored)) is not None:
        await bindings.check(p.key[1], binding)
    term_texts = read.file.terms.get(p.key)
    resolved = [
        read.resolved[t]
        for t in (term_texts.values.get("code_refs") or () if term_texts else ())
        if t in read.resolved and read.resolved[t].stored in final
    ]
    return _Write(p, stored, row, onto.Refs(final, view, resolved))


def _followed(org_row: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """A follow's `values` as the namespace reads the term: the org's fields, with the
    follow's own (an entity spec) and its aliases after the org's."""
    shared = ontology_doc.entry_fields(org_row)
    aliases = list(dict.fromkeys([*shared.get("aliases", ()), *values.get("aliases", ())]))
    return {**shared, **values, "aliases": aliases}


def _check_seed_move(
    input: OntologyFileInput,
    p: Planned,
    stored: Mapping[str, Any] | None,
    row: Mapping[str, Any],
    working: PlanView,
) -> None:
    """What a set_inherited action refuses of a seed relation's move: a decision relation
    is never hidden, the copy of a relation the org hides is not dropped while the row
    leaves the relation shown, and a show or a follow must not bring back a spelling
    another term took meanwhile."""
    kind, name = p.key
    if not onto.seed_name(kind, name):
        return
    scope = onto.scope_words(input.org, input.namespace)
    was_hidden = stored is not None and is_hidden(str(stored["status"]))
    if is_hidden(str(row["status"])) and not was_hidden and relations.is_reserved(name):
        text = _TEXT["relation_reserved"].format(name=name, namespace=scope)
        raise ValidationError(text, reason="relation_reserved", field="hide")
    before = working.terms.get(kind, name)
    if before is None:
        return
    after = term_of(row)
    if ontology_layers.drops_org_hidden_copy(before, after):
        # a `follow: seed` row, or a prune that leaves the copy out: as `transition`
        # refuses the follow
        text = _TEXT["org_hidden_copy"].format(name=name, org=input.org, namespace=scope)
        raise ValidationError(text, reason="not_inherited", field="name")
    action = None
    if before.hidden and not after.hidden:
        action = "show"
    elif before.copy_of and not after.copy_of:
        action = "follow"
    if action is None:
        return
    moved = NamespaceSetInheritedOntologyInput.model_validate(
        {
            "org": input.org,
            "namespace": input.namespace,
            "kind": kind,
            "name": name,
            "action": action,
        }
    )
    try:
        ontology_inherited.check_moved_spellings(moved, working, before, after)
    except ValidationError as e:
        raise ValidationError(applied_text(e.message), **e.extra) from None


# ─── The answer ────────────────────────────────────────────────────────────────


async def _counts(input: OntologyFileInput, rows: Sequence[Planned]) -> dict[str, int] | None:
    """{stored form: stored facts} of the spellings the plan's rows start reading as their
    relation, one read; None when it fails, noted on the answer, and for the org layer,
    which holds no facts: they are each namespace's."""
    if input.namespace == ORG_LAYER:
        return None
    forms = sorted(
        {
            f
            for p in rows
            if p.action not in ("refused", "untouched", "same")
            for f in ontology_consequences.relation_forms(p)
        }
    )
    if not forms:
        return {}
    try:
        return await namespace_tune.relation_form_counts(
            input.org, input.namespace, scope=request_scope(), forms=forms
        )
    except Exception as e:  # noqa: BLE001 — a count never blocks a plan
        op = onto.scope_op(input.namespace, "plan_ontology")
        degradations.partial(op, "verb_counts_unread", error_summary(e))
        return None


def _shown(field: str, value: Any, shown: Mapping[str, str]) -> Any:
    if field == "code_refs" and isinstance(value, list):
        return [shown.get(v, v) for v in value]
    return value


def _row_out(p: Planned, plan: _Plan, scope: str, counts: Mapping[str, int] | None) -> PlanRow:
    """The wire row of `p`, its consequence naming the scope as `scope` (`scope_words`)."""
    stored = plan.stored.get(p.key) or {}
    layer_move: LayerMove | None = None
    if p.action in ("follow", "hide", "show"):
        layer_move = p.action
    if p.loom is not None and p.result is not None:
        if p.loom.layer == "follow" and p.result.layer == "copy_of":
            layer_move = "copy"
    layer = p.result or p.loom or p.file
    inherited = None
    if layer is not None and layer.layer in ("follow", "copy_of"):
        inherited = ontology_layers.inherited_fields(*p.key, plan.org.get(p.key))
    fields = [
        PlanField(
            field=f.field,
            base=_shown(f.field, f.base, plan.shown),
            loom=_shown(f.field, f.loom, plan.shown),
            file=_shown(f.field, f.file, plan.shown),
            result=_shown(f.field, f.result, plan.shown),
            conflict=f.conflict,
        )
        for f in p.fields
    ]
    refusal = None
    if p.refusal is not None:
        refusal = PlanRefusal(reason=p.refusal.reason, field=p.refusal.field, text=p.refusal.text)
    return PlanRow(
        kind=p.key[0],
        name=p.key[1],
        action=p.action,
        cause=p.cause,
        by=str(stored.get("created_by") or ""),
        at=stored.get("updated_at"),
        fields=fields,
        consequence=ontology_consequences.consequence(
            p,
            scope,
            counts=counts,
            create_only=plan.opts.mode == "create_only",
            keep_loom=p.key in plan.opts.keep_loom,
        ),
        sha256=ontology_plan.loom_sha256(p.loom),
        refusal=refusal,
        layer_move=layer_move,
        inherited=inherited,
        type_delta=ontology_plan.type_delta(p),
    )


def _answer(
    input: OntologyFileInput, plan: _Plan, counts: Mapping[str, int] | None
) -> dict[str, Any]:
    scope = onto.scope_words(input.org, input.namespace)
    rows = [_row_out(p, plan, scope, counts) for p in plan.rows]
    adds_type = any(
        r.type_delta == 1 for r in rows if r.action not in ("refused", "untouched", "same", "kept")
    )
    first_types = None
    # an org plan's reach says where a type is a namespace's first (`first_type_in`)
    if plan.types_accepted == 0 and adds_type and input.namespace != ORG_LAYER:
        first_types = _TEXT["first_types"].format(namespace=input.namespace)
    return {
        "org": input.org,
        "namespace": input.namespace,
        "rows": rows,
        "totals": dict(sorted(Counter(r.action for r in rows).items())),
        "plan_sha256": ontology_plan.plan_sha256(plan.rows),
        "expect": [
            ExpectRow.model_validate({"kind": k[0], "name": k[1], "sha256": sha})
            for k, sha in ontology_plan.expect_of(plan.rows)
        ],
        "scope_mismatch": plan.scope_mismatch,
        "first_types": first_types,
        "types_accepted": plan.types_accepted,
        "offered_per_input": OFFERED_ONTOLOGY_NAMES,
        "version": input.starter,
    }


async def _last_applied(org: str, namespace: str, source: str | None) -> AppliedFile | None:
    """The version of `source` the namespace last applied; None when none is recorded and
    when the read fails, which the answer notes (`files_unread`)."""
    if source is None:
        return None
    files = await onto.listed_files(
        org, namespace, source, onto.scope_op(namespace, "plan_ontology")
    )
    return files[0][0] if files and files[0] else None


def _actor(org: str) -> str:
    """Who the caller is in `org` (`subject_in`), as the rows it writes there name it."""
    from server.auth.context import current_auth

    auth = current_auth()
    return subject_in(auth, org) if auth is not None and auth.subject else ""


# ─── The handlers ──────────────────────────────────────────────────────────────


async def handle_namespace_plan_ontology(
    input: NamespacePlanOntologyInput,
) -> NamespacePlanOntologyOutput:
    onto.refuse_org_layer(input.namespace)
    return (await plan_with_candidates(input))[0]


async def plan_with_candidates(
    input: NamespacePlanOntologyInput,
) -> tuple[NamespacePlanOntologyOutput, dict[Key, ontology_reach.Candidate]]:
    """The plan of `input`, and each row's term once applied as an org plan's reach reads
    it (`_candidates`)."""
    input = _check_input(input)
    read = await _read(input)
    planned, last = await asyncio.gather(
        _plan(input, read, _actor(input.org)),
        _last_applied(input.org, input.namespace, input.source),
    )
    answer = _answer(input, planned, await _counts(input, planned.rows))
    return NamespacePlanOntologyOutput(**answer, last_applied=last), _candidates(planned)


def _candidates(plan: _Plan) -> dict[Key, ontology_reach.Candidate]:
    """Each row's term as it stands once applied (a conflict as the file's, a row that
    stores nothing as it is now): its name, aliases and inverse, which a namespace term
    may shadow, whether it is accepted and has usage notes, which agents are told, and
    whether extraction offers it; a follow's with the inherited term's shared fields,
    which its own row does not store. The reach sets the change each row makes
    (`org_ontology._plan_reach`)."""
    out: dict[Key, ontology_reach.Candidate] = {}
    for p in plan.rows:
        term = p.result or p.loom or p.file
        if term is None:
            continue
        fields = term.fields
        if term.layer == "follow":
            shared = ontology_layers.inherited_fields(*p.key, plan.org.get(p.key)) or {}
            aliases = [*shared.get("aliases", ()), *fields.get("aliases", ())]
            fields = {**shared, **fields, "aliases": aliases}
        kind, name = p.key
        out[p.key] = ontology_reach.Candidate(
            kind,
            name,
            "change",
            spellings=ontology_reach.spellings(name, fields),
            accepted=term.status == "accepted",
            usage_notes=bool(fields.get("usage_notes")),
            offered=ontology_reach.offers(kind, name, fields, term.memory_facts),
        )
    return out


async def handle_namespace_apply_ontology(
    input: NamespaceApplyOntologyInput,
) -> NamespaceApplyOntologyOutput:
    onto.refuse_org_layer(input.namespace)
    return await apply(input)


# Awaited by an org apply before it writes: the plan's answer and its rows' terms once
# applied (`_candidates`).
BeforeWrite = Callable[[Mapping[str, Any], Mapping[Key, ontology_reach.Candidate]], Awaitable[None]]


async def apply(
    input: NamespaceApplyOntologyInput,
    *,
    before_write: BeforeWrite | None = None,
) -> NamespaceApplyOntologyOutput:
    """The apply of `input`; `before_write` is awaited with the plan's answer and its rows'
    terms once applied under the scope's claim, once nothing refuses it and before any row
    is stored, so an org apply reads where it reaches before it changes that (a failure
    there writes nothing)."""
    input = _check_input(input)
    # Every row stores `source` and `parent_type`: an older build's write would drop them.
    await machines.require_fleet(get_client(), type_tree.ONTOLOGY_TYPES_MIGRATION)
    actor = _actor(input.org)
    read = await _read(input)
    expect: dict[Key, str] | None = None
    if input.expect is not None:
        expect = {(e.kind, e.name): e.sha256 for e in input.expect}
    async with ontology_lease.scope_lease(input.org, input.namespace, apply=True):
        # the live sources claim, taken at the first row that sets a live binding and
        # released once the rows are stored, as a register holds it
        async with AsyncExitStack() as claim:
            plan = await _plan(input, read, actor, expect=expect, fresh=True, claim=claim)
            _refuse_unresolved(input, plan)
            await _gates(plan.writes)
            if before_write is not None:
                await before_write(_answer(input, plan, None), _candidates(plan))
            written = [
                w for w in plan.writes if w.stored is None or not onto.same_row(w.stored, w.row)
            ]
            if written:
                await store.insert_entries([w.row for w in written])
                onto.forget_rows(input.org, input.namespace, [w.row for w in written])
                metrics.record_ontology_apply_terms_written(len(written))
        org_layer = input.namespace == ORG_LAYER
        # the org layer's terms are filed as the org ops' rows are: under no namespace
        await audit.emit_many(
            _ORG_EVENT if org_layer else _EVENT,
            org=input.org,
            namespace="-" if org_layer else input.namespace,
            actor=actor,
            subjects=[_term_subject(input, w) for w in written],
        )
        skipped = [
            TermRef.model_validate({"kind": p.key[0], "name": p.key[1]})
            for p in plan.rows
            if p.action == "refused"
        ]
        # Only an apply of the whole file records its version: after one that left terms
        # out (`only`, or a refused term `skip` left out), a plan whose base is that version
        # would read them as applied and keep Loom's values.
        recorded = input.source is not None and input.only is None and not skipped
        unrecorded: BackendUnavailableError | None = None
        if recorded:
            try:
                await _record(input, ontology_plan.plan_sha256(plan.rows), len(written), actor)
            except BackendUnavailableError as e:
                # raised once the written terms have their ref rows: a re-run writes no term,
                # so it would write none of theirs
                unrecorded = e
    try:
        await _ref_rows(input, written, actor)
    except Exception as e:  # the caller must still learn the terms were written
        if unrecorded is not None:
            raise unrecorded from e
        raise
    if unrecorded is not None:
        raise unrecorded
    # No fact counts: the plan answered them, and a read after the claim would count
    # facts this apply did not see.
    answer = _answer(input, plan, None)
    applied = AppliedCounts(
        written=len(written), skipped=skipped, recorded=recorded, starter=_written_starter(written)
    )
    return NamespaceApplyOntologyOutput(**answer, applied=applied)


def _written_starter(written: Sequence[_Write]) -> str:
    """The starter, as `name@version`, that every written row records as its source; ''
    for none written, or rows of another source or of several starters."""
    sources = {str(w.row["source"]) for w in written}
    if len(sources) != 1:
        return ""
    (only,) = sources
    prefix = ontology_starters.SOURCE_PREFIX
    return only.removeprefix(prefix) if only.startswith(prefix) else ""


def _refuse_unresolved(input: NamespaceApplyOntologyInput, plan: _Plan) -> None:
    """422 `plan_refused`, writing nothing, when a conflict is unresolved, or a term is
    refused under `on_refusal: stop`; the rows ride in the details."""
    conflicts = [p for p in plan.rows if p.action == "conflict"]
    refused = [p for p in plan.rows if p.action == "refused"] if input.on_refusal == "stop" else []
    if not (conflicts or refused):
        return
    said = []
    if refused:
        said.append(f"{len(refused)} refused")
    if conflicts:
        said.append(_counted(len(conflicts), "conflict unresolved", "conflicts unresolved"))
    scope = onto.scope_words(input.org, input.namespace)
    rows = [_row_out(p, plan, scope, None) for p in [*conflicts, *refused]]
    raise ValidationError(
        _TEXT["plan_refused"].format(said=", ".join(said)),
        reason="plan_refused",
        rows=[r.model_dump(mode="json") for r in rows],
    )


def _counted(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


async def _gates(writes: Sequence[_Write]) -> None:
    """The fleet gates of what the rows store: a reserved status, a row of the org layer or
    a follow of an org term, and code refs."""
    if any(w.row["status"] in RESERVED for w in writes):
        await onto.require_layer_fleet()
    if any(w.row["namespace"] == ORG_LAYER or _follows_org(w.row) for w in writes):
        await onto.require_org_fleet()
    if any(set(w.row["code_refs"]) != set((w.stored or {}).get("code_refs") or ()) for w in writes):
        await code_refs.require_code_refs_writable()


def _follows_org(row: Mapping[str, Any]) -> bool:
    """Whether a row follows an org term, hidden or not: a status an older build, which
    never reads the org layer, would read as a term the namespace does not hold."""
    follows = row["status"] in ("follows", "tombstoned_follows")
    return follows and not onto.seed_name(str(row["kind"]), str(row["name"]))


async def _record(
    input: NamespaceApplyOntologyInput, plan_sha: str, written: int, actor: str
) -> None:
    """Record the version of the source applied, also when no term changed, under the
    scope's claim: at the later of now and a millisecond past the stored row's
    `applied_at`, so the later of two applies holds the current row whatever the hosts'
    clocks. 503 `files_unrecorded` when it cannot be, the terms written, which the handler
    raises once their ref rows are: a re-run records it and writes no term, except a prune
    with no base, which is refused with the same `expect` and steps again when planned
    again."""
    assert input.source is not None
    try:
        with query_step_tag("ontology.files"):
            held = await files_store.files(input.org, input.namespace, source=input.source)
            at = naive_utc_now_ms()
            if held:
                at = max(at, to_naive_utc(held[0]["applied_at"]) + _MS)
            row = files_store.applied_row(
                input.org,
                input.namespace,
                source=input.source,
                commit=input.commit or "",
                plan_sha256=plan_sha,
                terms_written=written,
                applied_by=actor,
                applied_at=at,
            )
            await files_store.record(row)
    except Exception as e:  # the terms are stored: say so; a re-run records the file
        raise BackendUnavailableError(
            _TEXT["files_unrecorded"].format(source=input.source),
            reason="files_unrecorded",
            retry_after_s=5,
        ) from e


async def _ref_rows(
    input: NamespaceApplyOntologyInput, written: Sequence[_Write], actor: str
) -> None:
    """The code-ref rows of each written term whose refs or liveness changed, once the
    claim is released, a few terms at a time (`namespace_ontology.write_ref_rows`). A term
    whose ref rows cannot change reads none, so an apply that rewrites only descriptions
    reads nothing here."""
    gate = asyncio.Semaphore(_REF_ROWS_CONCURRENCY)

    async def one(w: _Write, live_after: bool) -> None:
        async with gate:
            key = (input.org, input.namespace, str(w.row["kind"]), str(w.row["name"]))
            with sequential_reads():
                live = await onto.live_rows(input.org, input.namespace, w.stored)
            await onto.write_ref_rows(key, live_after, w.stored, w.refs, live, actor)

    after = [(w, refs_live(str(w.row["status"]))) for w in written]
    moved = [(w, live) for w, live in after if onto.ref_rows_move(w.stored, w.refs.final, live)]
    await asyncio.gather(*(one(w, live) for w, live in moved))


def term_audit_subject(
    input: NamespaceApplyOntologyInput,
    *,
    kind: str,
    name: str,
    action: str,
    before: str,
    after: str,
) -> dict[str, Any]:
    """One written term's audit row: what it did (`before` is '' for a new term) and from
    which commit or starter (Loom's own `name@version`, as `_check_input` names it), never
    the source label, which a writer chose, nor a digest of the document or the plan, which
    would confirm a guess of a short text they hold: loom.audit_log outlives erasures
    (`register_audit_subject`'s rule)."""
    return {
        "kind": kind,
        "name": name,
        "action": action,
        "status_before": before,
        "status_after": after,
        "layer": _layer(input),
        "source_class": _source_class(input),
        "commit": input.commit or "",
        "starter": input.starter or "",
    }


def _source_class(input: OntologyFileInput) -> str:
    """What an apply's rows came from: a file, a starter, or '' for terms that keep their
    recorded source (`keep_source`)."""
    if input.keep_source:
        return ""
    return "starter" if input.starter is not None else "file"


def _term_subject(input: NamespaceApplyOntologyInput, w: _Write) -> dict[str, Any]:
    return term_audit_subject(
        input,
        kind=str(w.row["kind"]),
        name=str(w.row["name"]),
        action=w.planned.action,
        before="" if w.stored is None else _audited_status(w.stored),
        after=_audited_status(w.row),
    )


def _audited_status(row: Mapping[str, Any]) -> str:
    """The status the list serves for the row: a hidden seed relation reads tombstoned."""
    return served_status(
        str(row["status"]), seed=onto.seed_name(str(row["kind"]), str(row["name"]))
    )


def apply_audit_subject(
    input: NamespaceApplyOntologyInput, response: dict[str, Any]
) -> dict[str, Any]:
    """The apply's summary row: counts and the commit, filed under no term, with the starter
    applied, or the one starter every term a `keep_source` apply wrote kept (a bulk Accept
    of a starter's pending terms)."""
    applied = response.get("applied") or {}
    accepted = sum(
        1
        for r in response.get("rows") or ()
        if r.get("action") not in ("refused", "untouched", "same", "kept", "conflict")
        and any(
            f.get("field") == "status"
            and f.get("loom") == "pending"
            and f.get("result") == "accepted"
            for f in r.get("fields") or ()
        )
    )
    return {
        "kind": "-",
        "name": "-",
        "action": "apply",
        "written": int(applied.get("written") or 0),
        "skipped": len(applied.get("skipped") or ()),
        "accepted": accepted,
        "totals": response.get("totals") or {},
        "layer": "namespace",
        "source_class": _source_class(input),
        "commit": input.commit or "",
        "starter": str(response.get("version") or applied.get("starter") or ""),
    }
