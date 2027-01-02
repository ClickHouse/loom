"""memory.instructions_plan: the edit that brings a repository's instruction file up to date
with the rules Loom holds for it.

The client sends the repository's instruction files (the plugins redact them first) and
names the target. The plan reads the memories tagged for the repository in up to four
namespaces, keeps the decided rules a person stated (`_judge`), ranks them by how much they
helped (`usage_score`), then recency, and drops the ones a file the client loads at session
start already states. It rewrites a line Loom wrote earlier whose memory changed, removes
one whose memory went away or is out of date (a PR or issue its text calls unfinished merged
or closed since), and marks a line that already states a rule with that rule's marker. Rules
close in meaning to a file line are listed, not added: an embedding cannot tell a paraphrase
from a contradiction. Agents read the file as trusted, so a memory whose text was copied from
outside Loom is never written into it: the plan names it in `copied`, for a person to review
and write again as their own. Nor is a memory whose label carries items, which only some
readers may open: the plan reads none, names those it left out in `restricted` to a caller
every item's list admits, and leaves as the file holds it a line whose memory's current
version moved to such a label.

It writes nothing. The answer is line edits of the target as received, the new text and a
diff; the client applies them to its own file while that file still hashes to
`base_sha256`. File text is never logged or stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import posixpath
import re
import shlex
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

import numpy as np

from server.auth import namespace_labels
from server.code.app.index.instructions_lint import is_instruction_file
from server.core import label_scope, request_work
from server.core.background import gather_or_cancel
from server.core.ch import get_client, uncounted_in_request
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.ifc import copied_class
from server.core.listed_names import quoted_name
from server.core.naming import is_shadow, shadow_of, target_of
from server.core.per_item_scope import Rows
from server.embedding.documents import document_vectors
from server.embedding.embedder import Embedder, get_embedder, no_semantic_embedder
from server.identity.app.namespace import namespace_is_own
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.llm.embedding_route import Stored
from server.memory.api.models_instructions import (
    MAX_FILE_BYTES,
    RESTRICTED_MAX,
    InstructionCopied,
    InstructionEdit,
    InstructionLine,
    InstructionRefusal,
    InstructionRestricted,
    InstructionsPlanInput,
    InstructionsPlanOutput,
    PlanReason,
    RefusalReason,
)
from server.memory.app.conflicts import _resolve_threshold
from server.memory.app.embedder_calibration import resolve_calibration
from server.memory.app.event_ref_reads import marked_memories, trunk_reach
from server.memory.app.instruction_hide import BOTH, CLIENT_BIT, client_mask
from server.memory.app.instructions import (
    identity_of,
    label_heads,
    normalise_repo,
    resolve_namespaces,
)
from server.memory.app.reinforcement import fetch_folds
from server.memory.domain import served_label
from server.memory.domain.event_refs import EventFlag, phrase
from server.memory.domain.instruction_lines import (
    NIL_ID,
    REDACTED,
    Doc,
    Edits,
    TextRefusal,
    apply,
    default_target,
    ends_with_marker,
    file_markers,
    id12,
    marker_for,
    parse,
    render,
    restates_tokens,
    rule_lines,
    rule_text,
    rule_tokens,
    startup_paths,
    unified_diff,
)
from server.memory.domain.labels import left_by_a_move
from server.memory.domain.memory_stage import person_attested, said_by_of, stage_of
from server.memory.domain.provenance import fenced_class
from server.memory.domain.sensitivity import HIGH, MEDIUM, detect_sensitivity
from server.memory.domain.trust import hash_is_set, row_content_sha256
from server.memory.store import instructions as store
from server.memory.store.curator import served_days_of
from server.memory.store.instructions import REFS_PER_NAMESPACE, Located, LocateTooBroad, RefRow
from server.memory.store.reads import (
    heads_by_ids,
    label_heads_by_identity_keys,
    memory_rows_by_identity_keys,
)
from server.memory.store.rows import IdentityKey, MemoryRow
from server.observability import degradations
from server.observability.metrics import record_instruction_plan
from server.observability.otel import traced
from server.operations.base import Role

_PLAN = "memory.instructions_plan"
# Keys the locate returns, newest first; past it the scan is cut (`truncated`).
LOCATE_CAP = 20_000  # not a setting: the op's p99 budget is sized on it
# Automatic candidates whose folded score is read, best by their write's count and recency.
PRE_RANK = 2_000
# Automatic candidates whose current version is read, best by how much they helped.
HEAD_POOL = 200
SERVED_WINDOW_DAYS = 14  # not a setting: the clients say "of the last 14 days"
# File lines compared with the rules, the startup files' first.
MAX_RULE_LINES = 400  # not a setting: the op's p99 budget is sized on it
EMBED_TIMEOUT_S = 3.0  # not a setting: fits inside the op's p99 budget
# Codex stops reading an instruction file here; a line past it must not hide a memory.
CODEX_MAX_BYTES = 32_768  # not a setting: Codex's own read limit
LONG_FILE_LINES = 200
# Candidates past `limit` the selection looks at, so `more_ready` can say more are ready.
_LOOKAHEAD = 10
# The rules left out for their items a plan reads, the newest first, to name at most
# `RESTRICTED_MAX` of those the caller is admitted to.
RESTRICTED_READ = 1_000  # not a setting: a statement bound
# A failed read of the restricted rules checks the caller against at most this many
# item-carrying sets, in shadow and id order, before it notes the failure.
UNREAD_NOTE_SETS = 20  # not a setting: bounds the item check of a failed read
# The passes a plan takes: a pass that read in full a head the label scope leaves out is
# void, and the plan reads once more from the locate (`_plan`).
_PASSES = 2

_ID12 = re.compile(r"^[0-9a-f]{12}$")
_CHANGED = "that memory changed since it was added"
# Why a memory whose text was copied from outside Loom is no rule (`InstructionCopied`).
_COPIED_LEFT_OUT = (
    "copied from outside Loom, so never written into an instruction file: a person who "
    "reviews it and writes it again with memory.set stores it as their own"
)
_COPIED_NOT_REWRITTEN = (
    "changed to text copied from outside Loom, so its line keeps the file's text: a person "
    "who reviews it and writes it again with memory.set stores it as their own"
)
# The statuses a located memory counts in `repo_tagged` with.
_SCANNED_STATUSES = ("active", "conflicted", "proposed")
_SKILL_COMMAND = (
    "loom skill save --from-memory {target} --namespace {namespace} --name <name> "
    "--description '<when to use it>'"
)
# The refusal detail of a memory whose namespace's out-of-date check could not be read.
_OUT_OF_DATE_UNREAD = "out-of-date check unavailable; run the plan again"
# The X3 cause of a failed out-of-date read, by exception class name, so the memory app
# needs no import from the code domain (`RegistryUnread`); any other failure reads
# "the check could not be read".
_OOD_CAUSE = {
    "RegistryUnread": "the server has not read its repository list since it started",
    "IncompleteRead": "too many event references to check",
}

Key = tuple[str, str]  # (namespace, memory_id)


class IncompleteRead(Exception):
    """The out-of-date read came back full: a memory it left out may be out of date too."""


def _gap(feature: str, cause: str, fix: str) -> str:
    """An X3 line for a check the plan could not run."""
    return f"unavailable: {feature} — {cause}; {fix}"


def _partial(feature: str, cause: str, fix: str) -> str:
    """An X3 line for a check the plan ran in part."""
    return f"partial: {feature} — {cause}; {fix}"


# ---- the request's files


@dataclass(frozen=True, slots=True)
class _Files:
    texts: dict[str, str]  # path → text as received
    target: str
    new_file: bool  # the target was not sent: the plan creates it
    docs: dict[str, Doc]  # every sent file and the target
    startup: set[str]  # the files the client loads at session start, the target among them

    @property
    def old_text(self) -> str:
        return self.texts.get(self.target, "")

    @property
    def marked(self) -> set[str]:
        """The 12 hex digits each marker of a startup file names."""
        return {
            marker_id for path in self.startup for _, marker_id, _ in file_markers(self.docs[path])
        }

    def editable(self, path: str, index: int) -> bool:
        """Whether the plan edits line `index` of `path`: a target line outside a generated
        block, which `loom instructions sync` rewrites from its source."""
        return path == self.target and index not in self.docs[path].generated


def _read_files(input: InstructionsPlanInput) -> _Files:
    """The request's files, checked: each an instruction file, each path once, each text at
    most 256 KiB in UTF-8, the target an instruction file. A client bug is a 422, never a
    reason."""
    texts: dict[str, str] = {}
    for f in input.files:
        if not is_instruction_file(f.path):
            raise ValidationError(f"files: {f.path} is not an instruction file")
        if f.path in texts:
            raise ValidationError(f"files: {f.path} is sent twice")
        if len(f.text.encode()) > MAX_FILE_BYTES:
            raise ValidationError(f"files: {f.path} is over 256 KiB")
        texts[f.path] = f.text
    target = input.target_path or default_target(texts, input.client)
    if not is_instruction_file(target):
        raise ValidationError(f"target_path: {target} is not an instruction file")
    docs = {path: parse(text) for path, text in texts.items()}
    docs.setdefault(target, parse(""))
    return _Files(
        texts=texts,
        target=target,
        new_file=target not in texts,
        docs=docs,
        startup=startup_paths(texts, input.client, target),
    )


def _named_ids(memory_ids: Iterable[str]) -> list[tuple[str, str]]:
    """(as named, the id or its 12 hex digits in lower case) for each named memory."""
    out = []
    for raw in memory_ids:
        lowered = raw.strip().lower()
        if _ID12.match(lowered):
            out.append((raw, lowered))
            continue
        try:
            out.append((raw, str(UUID(lowered))))
        except ValueError:
            raise ValidationError(
                f"memory_ids: {raw[:40]} is neither a memory id nor its first 12 hex digits"
            ) from None
    return out


# ---- memories


@dataclass(frozen=True, slots=True)
class _Memory:
    """A memory the plan may read: its namespace, id and identity key."""

    namespace: str
    memory_id: str
    identity: IdentityKey  # (org, namespace, agent, user_id, session_id, memory_key)
    pinned: bool = False
    reinforcement: int = 0  # its write's count, before any use
    updated: float = 0.0  # epoch seconds of its newest tagged version

    @property
    def key(self) -> Key:
        return self.namespace, self.memory_id

    @property
    def memory_key(self) -> str:
        return self.identity[5]

    @property
    def agent(self) -> str:
        return self.identity[2]

    @property
    def user_id(self) -> str:
        return self.identity[3]

    @classmethod
    def of_located(cls, org: str, r: Located) -> _Memory:
        return cls(
            namespace=r.namespace,
            memory_id=r.memory_id,
            identity=identity_of(org, r),
            pinned=r.pinned,
            reinforcement=r.reinforcement_count,
            updated=r.updated_at.timestamp(),
        )

    @classmethod
    def of_ref(cls, org: str, r: RefRow) -> _Memory:
        return cls(
            namespace=r.namespace,
            memory_id=r.memory_id,
            identity=identity_of(org, r),
        )

    @classmethod
    def of_head(cls, head: MemoryRow) -> _Memory:
        return cls(
            namespace=head.namespace,
            memory_id=str(head.memory_id),
            identity=(
                head.org,
                head.namespace,
                head.agent,
                head.user_id,
                head.session_id,
                head.memory_key,
            ),
        )


@dataclass(frozen=True, slots=True)
class _Reading:
    """What a memory's current version says as a rule."""

    sha: str  # the stored content hash, the one a marker carries
    said_by: str
    stage: str
    text: str  # the line's text as a reader is served it; "" when `refusal` is set
    refusal: TextRefusal  # rule_text's refusal of the value


def _reading(head: MemoryRow) -> _Reading:
    sha = row_content_sha256(head)
    stage = stage_of(
        head.memory_type,
        head.tags,
        person_attested=person_attested(head.verified_by, head.verified_sha256, sha),
        pinned=head.pinned,
    )
    text, refusal = rule_text(head.value)
    if text:
        # A decided idea keeps its hedge in storage; the file gets the option alone.
        text = served_label.text(text, stage, head.memory_type, json_text=False)
    return _Reading(sha, said_by_of(head.tags), stage, text, refusal)


def _gone(memory: _Memory, head: MemoryRow) -> bool:
    """A deleted version, or another memory now under its key (a restore)."""
    return (
        head.tombstoned_at is not None
        or head.status == "tombstoned"
        or str(head.memory_id) != memory.memory_id
    )


def _expired(head: MemoryRow) -> bool:
    now = naive_utc_now()
    ends = (head.expires_at, head.valid_to, head.invalid_at)
    return any(end is not None and to_naive_utc(end) <= now for end in ends)


def _sensitive_line(text: str, marker: str) -> bool:
    return detect_sensitivity(render(text, marker)) in (MEDIUM, HIGH)


def declined_at(ref: RefRow | None, sha8: str) -> bool:
    """A review refused the memory at this hash: a declined rewrite beside a line that stays,
    or a declined line."""
    return ref is not None and (
        ref.declined_sha8 == sha8 or (ref.state == "declined" and ref.content_sha8 == sha8)
    )


@dataclass(slots=True)
class _Rule:
    """An eligible memory and the line it writes."""

    memory: _Memory
    text: str
    sha: str
    named: bool
    also_in: str = ""

    @property
    def marker(self) -> str:
        return marker_for(self.memory.memory_id, self.sha)


@dataclass(frozen=True, slots=True)
class _Cited:
    """A line of a startup file whose marker names exactly one memory the plan may read."""

    path: str
    index: int
    sha8: str  # the hash the line's marker carries
    memory: _Memory


@dataclass(frozen=True, slots=True)
class _FileLine:
    path: str
    index: int
    text: str  # the rule text of the line (rule_lines)
    tokens: tuple[str, ...]  # its rule_tokens


# ---- the plan


@dataclass(frozen=True)
class _Copied:
    """The verdict on a memory whose text was copied from outside Loom: its class."""

    source_class: str


def _copied_class(head: MemoryRow) -> str:
    """The class of a memory whose text was copied from outside Loom, '' for Loom's own: a
    row stored with no class, or one this build does not know, counts as copied
    (`provenance.fenced_class`)."""
    return copied_class(fenced_class(head.source_class))


class _Planner:
    """One pass of a plan, step by step. `_pass` calls the steps in order; each
    fills the answer `out` and the state the later steps read."""

    def __init__(
        self,
        input: InstructionsPlanInput,
        tag: str,
        namespaces: list[str],
        files: _Files,
        named_ids: list[tuple[str, str]],
        out: InstructionsPlanOutput,
    ) -> None:
        self.input = input
        self.named_ids = named_ids
        self.org = input.org
        self.tag = tag
        self.namespaces = namespaces
        self.files = files
        self.out = out
        self.scanned = out.scanned
        self.scope = request_scope()
        self.too_broad = False
        self.located: list[Located] = []
        self.by_id12: dict[str, dict[Key, Located]] = defaultdict(dict)
        self.refs: dict[Key, RefRow] = {}
        # The namespaces whose refs, or their shadow's, pass the read's cap: the plan
        # proposes nothing of their memories (`read_refs`).
        self.refs_over: set[str] = set()
        self.refs_by_id12: dict[str, list[RefRow]] = defaultdict(list)
        self.named: list[tuple[str, _Memory]] = []
        self.in_scan: set[Key] = set()
        self.auto: list[_Memory] = []
        self.pool: list[_Memory] = []
        self.cited: list[_Cited] = []
        self.heads: dict[IdentityKey, MemoryRow] = {}
        self.eligible: list[_Rule] = []
        self.edits = Edits()
        self.rewritten: set[str] = set()
        self.start_lines: list[_FileLine] = []
        self.thresholds: dict[tuple[str, str], float] = {}
        # The flag of each out-of-date memory the plan read, and the namespaces whose
        # out-of-date check was read (or had nothing to check).
        self.out_of_date: dict[Key, EventFlag] = {}
        self.out_of_date_read: set[str] = set()
        # Cited memories whose current version moved to a label that carries items.
        self.moved: set[IdentityKey] = set()

    # -- 1. find the repository's memories

    async def locate(self) -> None:
        """The keys tagged for the repository, under the request's read scope. Past the
        locate's row ceiling the plan goes on with none: named full ids and cited lines
        that refs know still work."""
        try:
            with traced("instructions.locate"):
                self.located = await store.locate_repo_keys(
                    self.org, self.namespaces, self.tag, scope=self.scope, cap=LOCATE_CAP
                )
        except LocateTooBroad as e:
            degradations.partial(_PLAN, "locate_too_broad", e)
            self.too_broad = True
            self.scanned.truncated = True
            self.out.unavailable.append(
                _partial(
                    "rules from Loom",
                    f"{self._names()} {self._holds()} too many memories for this "
                    "repository to scan",
                    'name one: open it on the Memories page, click Copy id, and say "add <id>"',
                )
            )
        self.scanned.truncated |= len(self.located) >= LOCATE_CAP

    def _names(self) -> str:
        return ", ".join(self.namespaces)

    def _holds(self) -> str:
        return "holds" if len(self.namespaces) == 1 else "hold"

    async def _label(self) -> label_scope.LabelScope:
        """The request's label scope of the plan's namespaces with no requested version, as
        the locate reads them (`locate_repo_keys`)."""
        return label_scope.without_requested(await label_scope.scope(self.org, self.namespaces))

    async def read_refs(self) -> None:
        """The repository's refs under the names the locate reads, watermark rows left
        out: the plan's namespaces and their readable derived shadows, since a ref is
        stored under its memory's own namespace. Only those names are read, each whole up
        to the read's cap, so a ref of another namespace never shapes this plan. Under a
        token narrowed to one user only that user's are read: a ref copies its memory's
        identity, so another user's memory never shapes this plan, nor counts toward the
        cap. A namespace whose refs, or its shadow's, pass the cap is in `refs_over`, and
        none of its refs is kept: which ones a read keeps depends on refs of rows under
        sets the caller does not read. The plan proposes nothing of its memories, as the
        locate's ceiling leaves it none, and says so. A readable shadow holds refs of
        such rows, and the read selects them, so it runs uncounted in the request, with
        the op alone in its `log_comment` (`ch.uncounted_in_request`): counted, it would
        make the request's statements tell those rows. What it logs is logged once it
        ends."""
        names = label_scope.read_names(await self._label(), table="loom.memory")
        with uncounted_in_request():
            read = await store.refs_for_repo(
                self.org, self.tag.removeprefix("repo:"), names, scope=self.scope
            )
        self.refs_over = {target_of(name) for name in read.over}
        if self.refs_over:
            over = sorted(self.refs_over)
            degradations.partial(_PLAN, "refs_over_cap", ", ".join(over))
            self.scanned.truncated = True
            self.out.unavailable.append(
                _partial(
                    "rules from Loom",
                    f"{', '.join(over)} {'holds' if len(over) == 1 else 'hold'} more than "
                    f"{REFS_PER_NAMESPACE:,} instruction-file refs for this repository",
                    f"no step brings {'its' if len(over) == 1 else 'their'} rules into a "
                    "plan, which cannot tell which lines a review declined or kept: write "
                    "any of them into the file by hand",
                )
            )
        for key, ref in read.refs.items():
            if key[1] != NIL_ID and target_of(ref.namespace) not in self.refs_over:
                self.refs[key] = ref

    def _refs_over(self, namespace: str) -> bool:
        """Whether a memory of `namespace` is one the plan proposes nothing of (`read_refs`)."""
        return target_of(namespace) in self.refs_over

    async def forget_unreadable(self) -> None:
        """Forget each located key, and each ref a marker of a startup file names, whose
        head the request's label scope leaves out (`label_scope.admits` over
        `instructions.label_heads`, inside the plan's per-item ceiling), before any step
        reads either. Such a memory answers as one the locate did not return: by name, in
        every count and as a cited line.

        The locate judges a key's newest tagged version, and the key's head can be a later
        one. It judges no memory that only a ref names. A key is judged by its head under
        the name it is stored under, live or deleted; a key with no head is left to the
        plan's read of every head it serves (`read_heads`), which reads in full only the
        heads it serves. A scope that reads no label column reads nothing: it holds of
        every version of a key alike. A marked ref of a row the scope leaves out joins the
        read, so it runs uncounted in the request, as `read_refs` does, and with no span:
        its statements, rows and bytes, and whether it ran, would tell such a row. What it
        logs is logged once it ends."""
        label = await self._label()
        if not label.reads_labels:
            return
        marked = self.files.marked
        rows: list[Located | RefRow] = [*self.located]
        rows += [ref for ref in self.refs.values() if id12(ref.memory_id) in marked]
        if not rows:
            return
        with uncounted_in_request():
            heads = await label_heads(identity_of(self.org, r) for r in rows)
        hidden = {
            key
            for key, head in heads.items()
            if not label_scope.admits(head, label, table="loom.memory")
        }
        self.located = [r for r in self.located if identity_of(self.org, r) not in hidden]
        self.refs = {
            key: ref for key, ref in self.refs.items() if identity_of(self.org, ref) not in hidden
        }

    async def name_restricted(self) -> None:
        """Fill `restricted` with the rules left out because their label carries items whose
        every list admits the caller, skipping keys the plan already located live or was
        named. Reads nothing for a count_only plan, and checks no item when the shadows hold
        no rule under a set that carries items."""
        if self.input.count_only:
            return
        carrying: dict[str, frozenset[int]] = {}
        try:
            carrying = await namespace_labels.sets_with_items(self.org, self.namespaces)
            if not carrying:
                return
            with traced("instructions.restricted"):
                found = await store.locate_per_item_keys(
                    self.org,
                    carrying,
                    self.tag,
                    user_id=self.input.user_id,
                    scope=self.scope,
                    cap=RESTRICTED_READ,
                )
        except Exception as e:  # noqa: BLE001 — advisory names; the plan stands without them
            first = sorted((s, i) for s, ids in carrying.items() for i in ids)[:UNREAD_NOTE_SETS]
            if not first:  # unread label state admits no caller
                return
            sets = frozenset(first)
            label = await namespace_labels.scope_with_items(self.org, self.namespaces, sets=sets)
            if label.per_item:
                broad = isinstance(e, LocateTooBroad)
                degradations.partial(
                    _PLAN, "restricted_too_broad" if broad else "restricted_unread", e
                )
            return
        if not found:
            return
        label = await namespace_labels.scope_with_items(
            self.org, self.namespaces, sets=frozenset((h.namespace, h.label_set_id) for h in found)
        )
        # A disclosed kept row is copied into the target and kept: its key is planned once.
        planned = {(target_of(r.namespace), r.memory_key) for r in self.located if r.live}
        planned |= {(target_of(m.namespace), m.memory_key) for _, m in self.named}
        self.out.restricted = [
            InstructionRestricted(
                memory_id=h.memory_id, key=h.memory_key, namespace=target_of(h.namespace)
            )
            for h in found
            if h.label_set_id in label.per_item.get(h.namespace, ())
            and label_scope.removals_admit(label, target_of(h.namespace), h.reach_removed)
            and (target_of(h.namespace), h.memory_key) not in planned
        ][:RESTRICTED_MAX]

    def index(self) -> None:
        """The located keys and the refs by the first 12 hex digits of their memory id,
        which a named id and a marker find them by."""
        for r in self.located:
            self.by_id12[id12(r.memory_id)][(r.namespace, r.memory_id)] = r
        for ref in self.refs.values():
            self.refs_by_id12[id12(ref.memory_id)].append(ref)

    # -- 2. the named memories and the automatic candidates

    async def resolve_named(self) -> None:
        """Each named id as one memory, or refused: a 12-hex prefix through the located
        keys, a full id through them or, when not located, through the head of its id in
        the plan's namespaces."""
        unlocated: list[tuple[str, str]] = []
        for as_named, wanted in self.named_ids:
            if len(wanted) == 12:
                self._name_by_prefix(as_named, wanted)
                continue
            found = [m for m in self.by_id12[id12(wanted)].values() if m.memory_id == wanted]
            if found:
                self._add_named(as_named, _Memory.of_located(self.org, self._first(found)))
            else:
                unlocated.append((as_named, wanted))
        if unlocated:
            await self._name_by_head(unlocated)

    def _first(self, rows: Sequence[Located]) -> Located:
        """The row of the earliest namespace in the plan's order, where a derived shadow's
        row takes its target's place: the plan names targets alone."""
        return min(rows, key=lambda r: self.namespaces.index(target_of(r.namespace)))

    def _name_by_prefix(self, as_named: str, prefix: str) -> None:
        found = list(self.by_id12[prefix].values())
        if len(found) == 1:
            self._add_named(as_named, _Memory.of_located(self.org, found[0]))
        elif found:
            self._refuse(as_named, "ambiguous_prefix")
        elif self.too_broad:
            detail = (
                f"{self._names()} {self._holds()} too many memories for this repository to "
                "look up a 12-character id; copy the full id from the Memories page (Copy id)"
            )
            self._refuse(as_named, "not_found", detail)
        else:
            self._refuse(as_named, "not_found")

    async def _name_by_head(self, unlocated: list[tuple[str, str]]) -> None:
        ids = [wanted for _, wanted in unlocated]
        found = await asyncio.gather(*(heads_by_ids(self.org, ns, ids) for ns in self.namespaces))
        for as_named, wanted in unlocated:
            head = next((heads[wanted] for heads in found if wanted in heads), None)
            # Another user's row under a narrowed token answers as a missing one.
            if head is None or not row_in_read_scope(self.scope, head.user_id, head.session_id):
                self._refuse(as_named, "not_found")
                continue
            memory = _Memory.of_head(head)
            self.heads[memory.identity] = head
            self._add_named(as_named, memory)

    def _add_named(self, as_named: str, memory: _Memory) -> None:
        if self._refs_over(memory.namespace):
            name = quoted_name(target_of(memory.namespace))
            detail = (
                f"{name} holds more than {REFS_PER_NAMESPACE:,} instruction-file refs for this "
                "repository, so the plan adds none of its rules"
            )
            self._refuse(as_named, "not_found", detail)
        elif all(m.key != memory.key for _, m in self.named):
            self.named.append((as_named, memory))

    def _refuse(self, as_named: str, reason: RefusalReason, detail: str = "") -> None:
        self.out.refused.append(
            InstructionRefusal(memory_id=as_named, reason=reason, detail=detail)
        )

    def classify(self) -> None:
        """Each live located memory counts in `repo_tagged`, then once more: in a count
        (waiting for review, conflicted, said by the assistant or nobody known), or as an
        automatic candidate. A named one is counted when its head is judged. One of a
        namespace in `refs_over` counts nowhere."""
        named = {m.key for _, m in self.named}
        for r in self.located:
            if not r.live or r.status not in _SCANNED_STATUSES or self._refs_over(r.namespace):
                continue
            key = (r.namespace, r.memory_id)
            self.scanned.repo_tagged += 1
            self.in_scan.add(key)
            if key in named:
                continue
            if r.status == "proposed":
                self.scanned.waiting_review += 1
            elif r.status == "conflicted":
                self.scanned.other += 1
            elif said_by_of(r.tags) in ("assistant", ""):
                self.scanned.said_by_assistant += 1
            else:
                self.auto.append(_Memory.of_located(self.org, r))

    async def rank(self) -> None:
        """Best first, by the write's count and recency, then by how much each helped for the
        first `PRE_RANK`; the first `HEAD_POOL` are read. Under count_only the folded scores
        are not read."""
        self.auto.sort(key=lambda m: (-m.reinforcement, -m.updated, m.memory_id))
        pre = self.auto[:PRE_RANK]
        if not self.input.count_only:
            helped = await self._read_helped(pre)
            pre.sort(key=lambda m: (-helped[m.key], -m.updated, m.memory_id))
        self.pool = pre[:HEAD_POOL]
        self.scanned.looked_at = len(self.pool)
        self.scanned.truncated |= len(self.auto) > HEAD_POOL

    async def _read_helped(self, memories: list[_Memory]) -> dict[Key, int]:
        """Each memory's score as last folded, by the rule of `usage_score.helped_sql`: the
        fold's row of that memory under the name it is stored in, never one of another copy
        of its key, in another session, under the other name or under other labels. A
        pinned memory ranks by its write's count."""
        helped = {m.key: m.reinforcement for m in memories}
        ranked = {
            (m.namespace, m.agent, m.user_id, m.memory_key, m.memory_id): m
            for m in memories
            if not m.pinned
        }
        folded = await fetch_folds(get_client(), org=self.org, keys=ranked)
        for own, hit in folded.items():
            if (m := ranked.get(own)) is not None:
                helped[m.key] = max(m.reinforcement, hit.score)
        return helped

    # -- 3. the lines Loom wrote earlier

    def find_cited(self) -> None:
        """The marked lines of the sent startup files whose marker names exactly one memory
        the plan may read: one located, or one a ref knows. A memory filed under another
        user is never one: its line is foreign and stays as it is. Nor is one of a
        namespace in `refs_over`: its line stays as the file holds it."""
        sent = [p for p in self.files.startup if p in self.files.texts]
        for path in sorted(sent):
            for index, marker_id, sha8 in file_markers(self.files.docs[path]):
                found = self._memories_of(marker_id)
                if len(found) == 1 and not self._refs_over(found[0].namespace):
                    self.cited.append(_Cited(path, index, sha8, found[0]))

    def _memories_of(self, marker_id: str) -> list[_Memory]:
        """The memories a marker's id names that the plan may read. A memory id has one
        current version across a namespace and its derived shadow, so a memory found under
        both names is one, followed from its namespace's version (`read_moved`)."""
        found = {key: _Memory.of_located(self.org, r) for key, r in self.by_id12[marker_id].items()}
        for ref in self.refs_by_id12[marker_id]:
            found.setdefault(ref.key, _Memory.of_ref(self.org, ref))
        return [
            m
            for m in found.values()
            if m.user_id in ("-", "", self.input.user_id)
            and not (is_shadow(m.namespace) and (target_of(m.namespace), m.memory_id) in found)
        ]

    async def read_heads(self) -> bool:
        """The current version of each named, ranked and cited memory not read yet, deleted
        ones included; Postgres heads when that authority is on. The read is by key and
        holds no label condition, so each head is judged by the request's label scope
        (`label_scope.admits`, inside the plan's per-item ceiling), which decides the
        request's store figures too (`judged_under`).

        False when the scope leaves one out, which makes the pass void. Only a scope that
        reads a label column leaves a head out, and under one `forget_unreadable` judged
        the key readable, or found no row of it: the head changed since. The pass
        resolved, counted and ranked a memory the request may not read, so no answer
        built on it is the one a plan gives without that memory."""
        wanted = [m for _, m in self.named] + self.pool + [c.memory for c in self.cited]
        keys = list(dict.fromkeys(m.identity for m in wanted if m.identity not in self.heads))
        label = await self._label()
        with traced("instructions.heads"):
            found = await memory_rows_by_identity_keys(
                keys, include_tombstoned=True, judged_under=label
            )
        if not all(label_scope.admits(head, label, table="loom.memory") for head in found.values()):
            return False
        self.heads |= found
        return True

    async def read_moved(self) -> None:
        """Follow each cited memory whose version under its namespace a labelled revision
        deleted (`left_by_a_move`) to its live version in the namespace's derived shadow.
        One the plan's label scope admits is the cited memory's head from then on, so its
        line is judged as any line and rewritten when it changed: a disclosure that drops
        a labelled row's items in place leaves it there under its entries' label alone.
        One the scope leaves out keeps its line as the file holds it (`moved`): under the
        plan's `none` ceiling a set that carries items is never admitted, whoever calls,
        nor is a set the request cannot read or this replica does not cache yet. Its label
        is read first, so no such version's text is read. A shadow with no live version
        leaves the memory deleted. Only a head deleted so is followed, so a plan whose
        lines all stand reads nothing. Both reads take the shadow's heads whatever the
        scope admits, so the scope decides the request's store figures before them
        (`request_work.withhold_store_parts_under`)."""
        moved = {
            (m.identity[0], shadow_of(m.namespace), *m.identity[2:]): m.identity
            for m in (c.memory for c in self.cited)
            if not is_shadow(m.namespace)
            and (head := self.heads.get(m.identity)) is not None
            and left_by_a_move(head)
        }
        if not moved:
            return
        with traced("instructions.moved"):
            label = await self._label()
            await request_work.withhold_store_parts_under(self.org, label)
            stored = await label_heads_by_identity_keys(list(moved))
            readable = [
                key
                for key, row in stored.items()
                if label_scope.admits(row, label, table="loom.memory")
            ]
            found = await memory_rows_by_identity_keys(readable) if readable else {}
        for key in stored:
            row = found.get(key)
            if row is not None and label_scope.admits(row, label, table="loom.memory"):
                self.heads[moved[key]] = row
            else:
                self.moved.add(moved[key])

    async def read_out_of_date(self) -> None:
        """Which named, pool and cited memories are out of date: one read per namespace
        that holds any, a derived shadow's rows apart from its target's, side by side. A
        namespace whose read failed stays out of `out_of_date_read`: nothing from it is
        added, rewritten or removed as out of date, and an `unavailable` line names it.
        The note `out_of_date_unread`, given when any read failed, lets a CI plan write
        nothing."""
        by_namespace: dict[str, list[_Memory]] = {ns: [] for ns in self.namespaces}
        for memory in [
            *(m for _, m in self.named),
            *self.pool,
            *(c.memory for c in self.cited),
        ]:
            by_namespace.setdefault(memory.namespace, []).append(memory)
        groups = {ns: memories for ns, memories in by_namespace.items() if memories}
        # A namespace with nothing to check is read: nothing in it can be out of date.
        self.out_of_date_read = set(self.namespaces) - groups.keys()
        with traced("instructions.out_of_date"):
            results = await _out_of_date_all(self.org, groups) if groups else []
        for ns, flags, cause in results:
            if flags is None:
                self.out.unavailable.append(
                    _gap(
                        "out-of-date check",
                        cause,
                        f"run the plan again in a minute (rules from {ns} were left out)",
                    )
                )
                continue
            self.out_of_date_read.add(ns)
            self.out_of_date.update(((ns, memory_id), flag) for memory_id, flag in flags.items())
        if any(flags is None for _, flags, _ in results):
            self.out.notes.append("out_of_date_unread")

    def _out_of_date_words(self, memory: _Memory) -> str:
        """The label of an out-of-date memory, such as `out of date: PR #812 merged
        2026-12-09`; empty for any other."""
        flag = self.out_of_date.get(memory.key)
        return f"out of date: {phrase(flag)}" if flag is not None else ""

    # -- 4. which memories may become rules

    def judge_all(self) -> None:
        """Named memories first, then the pool in rank order. A named one refused is listed
        in `refused`; every refusal counts in `scanned` once."""
        for as_named, memory in self.named:
            self._judge_one(memory, as_named=as_named)
        for memory in self.pool:
            self._judge_one(memory, as_named=None)

    def _judge_one(self, memory: _Memory, *, as_named: str | None) -> None:
        head = self.heads.get(memory.identity)
        named = as_named is not None
        verdict = self._judge(memory, head, named=named)
        if isinstance(verdict, _Rule):
            self.eligible.append(verdict)
            self.scanned.eligible += 1
            return
        if isinstance(verdict, _Copied):
            self._copied(memory, verdict.source_class, _COPIED_LEFT_OUT)
            if not named or memory.key in self.in_scan:
                self.scanned.other += 1
            return
        reason, detail = verdict
        if as_named is not None:
            self._refuse(as_named, reason, detail)
        if not named or memory.key in self.in_scan:
            self._count_refusal(reason, head)

    def _judge(
        self, memory: _Memory, head: MemoryRow | None, *, named: bool
    ) -> _Rule | _Copied | tuple[RefusalReason, str]:
        """The rule of an eligible memory, else (reason, detail) of the first check it
        fails, in order, else, when its text was copied from outside Loom, its class
        (`_Copied`): last, so a memory listed in `copied` needs only a person's write."""
        if head is None or _gone(memory, head) or head.status != "active":
            proposed = head is not None and head.status == "proposed"
            return "not_active", "waiting for review" if proposed else ""
        read = _reading(head)
        if not hash_is_set(read.sha):
            return "not_text", ""
        refusal = self._refusal(memory, head, read, named=named)
        if refusal is not None:
            return refusal
        if cls := _copied_class(head):
            return _Copied(cls)
        return _Rule(memory, read.text, read.sha, named)

    def _copied(self, memory: _Memory, source_class: str, reason: str) -> None:
        """List `memory` in `copied`, once."""
        if all(c.memory_id != memory.memory_id for c in self.out.copied):
            self.out.copied.append(
                InstructionCopied(
                    memory_id=memory.memory_id,
                    key=memory.memory_key,
                    namespace=memory.namespace,
                    source_class=source_class,
                    reason=reason,
                )
            )

    def _refusal(
        self, memory: _Memory, head: MemoryRow, read: _Reading, *, named: bool
    ) -> tuple[RefusalReason, str] | None:
        if _expired(head):
            return "expired", ""
        if self.tag not in head.tags:
            return "not_tagged_for_repo", ""
        if read.said_by not in ("user", "mixed") and not (named and read.said_by == ""):
            return "said_by_assistant", ""
        if read.stage not in ("decided", ""):
            return "undecided", ""
        if head.memory_type == "procedural":
            command = _SKILL_COMMAND.format(
                target=shlex.quote(f"{memory.namespace}/{memory.memory_key}"),
                namespace=shlex.quote(memory.namespace),
            )
            return "procedural", command
        if head.sensitivity in (MEDIUM, HIGH):
            return "sensitive", ""
        if head.user_id not in ("-", "", self.input.user_id):
            return "another_user", ""
        if read.refusal:
            return read.refusal, ""
        if _sensitive_line(read.text, marker_for(memory.memory_id, read.sha)):
            return "sensitive", ""
        if declined_at(self.refs.get(memory.key), read.sha[:8]):
            return "declined", ""
        if len(self.by_id12[id12(memory.memory_id)]) > 1:
            return "id_prefix_collision", ""
        if memory.namespace not in self.out_of_date_read:
            return "out_of_date", _OUT_OF_DATE_UNREAD
        if words := self._out_of_date_words(memory):
            return "out_of_date", words
        return None

    def _count_refusal(self, reason: str, head: MemoryRow | None) -> None:
        if reason == "said_by_assistant":
            self.scanned.said_by_assistant += 1
        elif reason == "undecided":
            self.scanned.undecided += 1
        elif reason == "declined":
            self.scanned.declined += 1
        elif reason == "not_active" and head is not None and head.status == "proposed":
            self.scanned.waiting_review += 1
        else:
            self.scanned.other += 1

    # -- 5. rewrite and remove the lines Loom wrote

    def plan_cited(self) -> None:
        """For each cited line, from facts about its memory only: remove the line of a
        memory that went away or is out of date, rewrite the line of one that changed,
        else leave it (the file wins on wording). A line whose namespace's out-of-date
        check could not be read is neither removed as out of date nor rewritten, nor is the
        line of a memory whose current version carries items (`moved`). Only
        target lines outside a generated block are edited; the others are listed with
        `applied` false."""
        for cited in self.cited:
            if cited.memory.identity in self.moved:
                continue
            head = self.heads.get(cited.memory.identity)
            ref = self.refs.get(cited.memory.key)
            line_text = self.files.docs[cited.path].lines[cited.index]
            applied = self.files.editable(cited.path, cited.index)
            reason = _removal(cited.memory, head) or self._out_of_date_words(cited.memory)
            if reason:
                # A reviewer kept this line when a Loom PR proposed removing it.
                if ref is None or ref.state != "kept" or ref.content_sha8 != cited.sha8:
                    self._remove(cited, line_text, reason, applied=applied)
                continue
            if cited.memory.namespace not in self.out_of_date_read:
                continue  # a rewrite writes the memory's text, which may be out of date
            assert head is not None  # `_removal` answers for a missing head
            read = _reading(head)
            sha8 = read.sha[:8]
            # A version waiting for review or in conflict is never written into the file,
            # nor text copied from outside Loom.
            if (
                cited.sha8 != sha8
                and head.status == "active"
                and not declined_at(ref, sha8)
                and REDACTED not in line_text
            ):
                if cls := _copied_class(head):
                    self._copied(cited.memory, cls, _COPIED_NOT_REWRITTEN)
                else:
                    self._rewrite(cited, line_text, read, applied=applied)

    def _remove(self, cited: _Cited, line_text: str, reason: str, *, applied: bool) -> None:
        marker = f"loom:{id12(cited.memory.memory_id)}.{cited.sha8}"
        self.out.removed.append(
            self._entry(
                cited.memory,
                marker,
                text=line_text,
                path=cited.path,
                line=cited.index + 1,
                reason=reason,
                applied=applied,
            )
        )
        if applied:
            self.edits.remove.add(cited.index)

    def _rewrite(self, cited: _Cited, line_text: str, read: _Reading, *, applied: bool) -> None:
        marker = marker_for(cited.memory.memory_id, read.sha)
        self.out.updated.append(
            self._entry(
                cited.memory,
                marker,
                text=read.text,
                path=cited.path,
                line=cited.index + 1,
                line_text=line_text,
                reason=_CHANGED,
                applied=applied,
            )
        )
        self.rewritten.add(cited.memory.memory_id)
        if applied:
            self.edits.replace[cited.index] = render(read.text, marker)

    def _entry(self, memory: _Memory, marker: str, **fields: Any) -> InstructionLine:
        return InstructionLine(
            memory_id=memory.memory_id,
            marker=marker,
            key=memory.memory_key,
            namespace=memory.namespace,
            **fields,
        )

    # -- 6. what is already stated, and what to add

    def select(self) -> list[_Rule]:
        """The eligible rules no loaded file holds yet, in rank order: every named one and
        at most `limit + _LOOKAHEAD` automatic ones. A rule whose marker a sent startup
        file carries is skipped (`marked`); one a ref holds in a file the client loads, at
        any path, is listed and never added again; one a startup line already states is
        marked on that line when the line is in the target. Only startup files count: a
        rule stated elsewhere alone is added, and `also_in` names that line."""
        self.start_lines, other_lines = self._file_lines()
        stated = self.files.marked
        need = CLIENT_BIT.get(self.input.client, BOTH)
        seen: set[tuple[str, ...]] = set()
        batch: list[_Rule] = []
        automatic = 0
        for rule in self.eligible:
            if id12(rule.memory.memory_id) in stated:
                if rule.memory.memory_id not in self.rewritten:
                    self.scanned.marked += 1
                continue
            ref = self.refs.get(rule.memory.key)
            if ref is not None and ref.state in ("present", "kept"):
                if client_mask(ref.loaded_by) & need == need:
                    self._stated_on_default_branch(rule, ref)
                    continue
            tokens = rule_tokens(rule.text)
            if tokens in seen:  # two memories, one rule
                continue
            seen.add(tokens)
            hit = next((f for f in self.start_lines if restates_tokens(tokens, f.tokens)), None)
            if hit is not None:
                self._stated_in_file(rule, hit)
            else:
                elsewhere = next(
                    (f for f in other_lines if restates_tokens(tokens, f.tokens)), None
                )
                if elsewhere is not None:
                    rule.also_in = f"{elsewhere.path}:{elsewhere.index + 1}"
                batch.append(rule)
                automatic += not rule.named
                if automatic == self.input.limit + _LOOKAHEAD:
                    break
        return batch

    def _file_lines(self) -> tuple[list[_FileLine], list[_FileLine]]:
        """The rule lines of the startup files and of the other sent files, the first
        `MAX_RULE_LINES` of them all, the startup files' first. A target line this plan
        removes or rewrites states nothing: its memory's replacement must not read as
        already stated or close by it."""
        gone = self.edits.remove | set(self.edits.replace)
        order = sorted(self.files.docs, key=lambda path: path not in self.files.startup)
        found = [
            (path, index, text)
            for path in order
            for index, text in rule_lines(self.files.docs[path])
            if not (path == self.files.target and index in gone)
        ]
        if len(found) > MAX_RULE_LINES:
            self.out.unavailable.append(
                _partial(
                    "close-match check",
                    f"over {MAX_RULE_LINES} rule lines",
                    f"only the first {MAX_RULE_LINES} were compared, so check the added "
                    "rules against the rest of the file by hand",
                )
            )
        lines = [_FileLine(p, i, t, rule_tokens(t)) for p, i, t in found[:MAX_RULE_LINES]]
        start = [line for line in lines if line.path in self.files.startup]
        return start, [line for line in lines if line.path not in self.files.startup]

    def _stated_on_default_branch(self, rule: _Rule, ref: RefRow) -> None:
        """A rule the default branch holds in a file the client loads that the client did
        not send (a line a reviewer moved into .claude/rules/ or a nested AGENTS.md):
        never added again, and never edited there."""
        self.scanned.already_stated += 1
        entry = self._entry(
            rule.memory, rule.marker, text=rule.text, path=ref.path, line=0, applied=False
        )
        if ref.content_sha8 == rule.sha[:8]:
            self.out.already_stated.append(entry)
        else:
            entry.reason = _CHANGED
            self.out.updated.append(entry)

    def _stated_in_file(self, rule: _Rule, hit: _FileLine) -> None:
        """A startup line states the rule: mark it in place when it is an editable target line
        the server saw whole and no marker ends it yet."""
        self.scanned.already_stated += 1
        line_text = self.files.docs[hit.path].lines[hit.index]
        markable = (
            self.files.editable(hit.path, hit.index)
            and REDACTED not in line_text
            and not ends_with_marker(line_text)
            and hit.index not in self.edits.mark
        )
        self.out.already_stated.append(
            self._entry(
                rule.memory,
                rule.marker,
                text=line_text,
                path=hit.path,
                line=hit.index + 1,
                applied=markable,
            )
        )
        if markable:
            self.edits.mark[hit.index] = rule.marker

    # -- 7. close matches

    async def drop_close(self, batch: list[_Rule]) -> list[_Rule]:
        """`batch` without the unnamed rules whose embedding is at or past their close cut
        (`_threshold`) against a startup line: those are listed in `close`, since an
        embedding cannot tell a paraphrase from a contradiction. A named rule is never
        checked: naming it is the decision to add it."""
        unnamed = [r for r in batch if not r.named]
        if not unnamed or not self.start_lines:
            return batch
        vectors = await self._embed(unnamed)
        if vectors is None:
            return batch
        rules = _unit(np.asarray(vectors[: len(unnamed)], dtype=np.float32))
        lines = _unit(np.asarray(vectors[len(unnamed) :], dtype=np.float32))
        similarity = rules @ lines.T
        close_ids: set[str] = set()
        for i, rule in enumerate(unnamed):
            j = int(similarity[i].argmax())
            if similarity[i, j] >= await self._threshold(rule):
                hit = self.start_lines[j]
                self.out.close.append(
                    self._entry(
                        rule.memory,
                        rule.marker,
                        text=rule.text,
                        path=hit.path,
                        line=hit.index + 1,
                        line_text=self.files.docs[hit.path].lines[hit.index],
                        applied=False,
                    )
                )
                close_ids.add(rule.memory.memory_id)
        return [r for r in batch if r.memory.memory_id not in close_ids]

    async def _embed(self, rules: list[_Rule]) -> list[list[float]] | None:
        """One vector per rule, then one per startup line (`_vectors`), or None with the X3
        line that says why."""
        if no_semantic_embedder():
            self.out.unavailable.append(
                _gap(
                    "close-match check",
                    "the server has no embedder that embeds by meaning",
                    "the Loom operator fixes the embedder problem `loom doctor` names, to "
                    "catch reworded rules",
                )
            )
            return None
        try:
            with traced("instructions.embed"):
                embedder = get_embedder()
                return await asyncio.wait_for(
                    self._vectors(embedder, rules), timeout=EMBED_TIMEOUT_S
                )
        except Exception as e:  # noqa: BLE001 — the close-match check is additive; lexical tiers stand
            degradations.partial(_PLAN, "close_match_unavailable", e)
            self.out.unavailable.append(
                _gap(
                    "close-match check",
                    "embedder unreachable",
                    "run the plan again later to catch reworded rules",
                )
            )
            return None

    async def _vectors(self, embedder: Embedder, rules: list[_Rule]) -> list[list[float]]:
        """The rules' vectors, then the startup lines': one call per namespace the rules are
        stored in, which an org's embedding route judges by that namespace and its rows'
        label removals, as it judged their writes (`document_vectors`). The startup lines,
        the client's own text, are judged as text of the plan's first namespace, the first
        the request names, and go in its call, alone when no rule is stored there: which
        route carries them never turns on how the rules rank. The calls run together,
        within one timeout."""
        first = self.namespaces[0]
        stored: dict[str, list[int]] = {first: []}
        for i, rule in enumerate(rules):
            stored.setdefault(rule.memory.namespace, []).append(i)
        calls = []
        for namespace, positions in stored.items():
            mine = [rules[i] for i in positions]
            removals = {e for r in mine for e in self.heads[r.memory.identity].reach_removed}
            texts = [r.text for r in mine]
            if namespace == first:
                texts += [f.text for f in self.start_lines]
            where = Stored(self.org, namespace, sorted(removals))
            calls.append(document_vectors(embedder, texts, path="memory", stored=where))
        found = await gather_or_cancel(*calls)
        vectors: list[list[float]] = [[] for _ in rules]
        for positions, answer in zip(stored.values(), found, strict=True):
            for n, i in enumerate(positions):
                vectors[i] = answer[n]
        # The first call's answer ends with the startup lines'.
        return vectors + found[0][len(stored[first]) :]

    async def _threshold(self, rule: _Rule) -> float:
        """The close cut for the rule, read once per plan for its namespace and type: the
        calibration's `instruction_close_threshold` (the namespace's calibration, else the
        cluster's), which is derived from rule lines. Without one (calibration off or not
        ready, or published by a build before the cut) the namespace's conflict gate for
        the rule's type. A namespace's own `conflict_threshold` is a write-time gate and
        does not move the cut. The cut of a derived shadow's row is resolved by the
        shadow's target: a shadow has no calibration, type or namespace row."""
        namespace = target_of(rule.memory.namespace)
        key = (namespace, self.heads[rule.memory.identity].memory_type)
        if key not in self.thresholds:
            calibration = await resolve_calibration(self.org, namespace)
            if calibration is not None and calibration.instruction_close_threshold > 0:
                self.thresholds[key] = calibration.instruction_close_threshold
            else:
                self.thresholds[key] = await _resolve_threshold(self.org, *key)
        return self.thresholds[key]

    # -- 8. what fits

    def fit(self, ready: list[_Rule]) -> tuple[list[_Rule], int]:
        """The rules to add: every named one of `ready`, then automatic ones up to `limit`
        in all, and for Codex only while the new text stays within the 32 KiB it reads.
        Returns them and how many the 32 KiB cut. A named one cut is refused `past_32_kib`;
        an automatic one adds the note `cut_at_32_kib`."""
        named = [r for r in ready if r.named]
        auto = [r for r in ready if not r.named]
        adds = named + auto[: max(0, self.input.limit - len(named))]
        self.scanned.more_ready = len(ready) - len(adds)
        if self.input.client != "codex":
            return adds, 0
        doc = self.files.docs[self.files.target]
        for n in range(len(adds)):
            trial = replace(self.edits, add=[render(r.text, r.marker) for r in adds[: n + 1]])
            if len(apply(doc, trial)[0].encode()) > CODEX_MAX_BYTES:
                self._cut(adds[n:])
                return adds[:n], len(adds) - n
        return adds, 0

    def _cut(self, rules: list[_Rule]) -> None:
        for rule in rules:
            if rule.named:
                as_named = next(a for a, m in self.named if m.key == rule.memory.key)
                self._refuse(as_named, "past_32_kib")
            elif "cut_at_32_kib" not in self.out.notes:
                self.out.notes.append("cut_at_32_kib")

    # -- 9. the answer

    async def build(self, adds: list[_Rule], cut: int) -> None:
        """The edits, the new text and the diff, the added entries, notes and reason."""
        for rule in adds:
            self.out.added.append(
                self._entry(rule.memory, rule.marker, text=rule.text, also_in=rule.also_in)
            )
        self.edits.add = [render(r.text, r.marker) for r in adds]
        with traced("instructions.render"):
            self._render()
        await self._label_entries()
        self.out.reason = self._reason(adds, cut)

    def _render(self) -> None:
        files, out = self.files, self.out
        old = files.old_text
        new, line_edits = apply(files.docs[files.target], self.edits)
        if new != old:
            out.new_text = new
            out.diff = unified_diff(files.target, old, new, new_file=files.new_file)
            out.edits = [
                InstructionEdit(op=e.op, line=e.line, lines=list(e.lines), marker=e.marker)
                for e in line_edits
            ]
        out.lines_after = len(new.splitlines())
        if out.lines_after > LONG_FILE_LINES:
            out.notes.append("over_200_lines")
        if (
            len(new.encode()) > CODEX_MAX_BYTES
            and posixpath.basename(files.target).startswith("AGENTS")
            and self.input.client != "codex"
        ):
            out.notes.append("over_32_kib")

    async def _label_entries(self) -> None:
        """Each entry's served days and whether its namespace is the caller's own."""
        entries = [
            *self.out.added,
            *self.out.updated,
            *self.out.removed,
            *self.out.already_stated,
            *self.out.close,
        ]
        by_ns: dict[str, list[InstructionLine]] = defaultdict(list)
        for entry in entries:
            by_ns[entry.namespace].append(entry)
        await asyncio.gather(*(self._label_in(ns, of) for ns, of in by_ns.items()))

    async def _label_in(self, ns: str, entries: list[InstructionLine]) -> None:
        own, days = await asyncio.gather(
            # A derived shadow has no directory row: its target is the one a caller owns.
            namespace_is_own(self.org, target_of(ns)),
            served_days_of(
                self.org, [(ns, e.memory_id) for e in entries], window_days=SERVED_WINDOW_DAYS
            ),
        )
        for entry in entries:
            entry.own_namespace = own
            entry.served_days = days.get(entry.memory_id, 0)

    def _reason(self, adds: list[_Rule], cut: int) -> PlanReason:
        """Why nothing was added, "" when something was. `updated` and `removed` may hold
        entries under any reason: the edits carry them. A scan cut at the locate's ceiling,
        or one that left out a namespace in `refs_over`, found memories it could not read,
        never none."""
        if adds:
            return ""
        if (
            self.scanned.repo_tagged == 0
            and not self.cited
            and not self.too_broad
            and not self.refs_over
        ):
            return "no_repo_tagged_memories"
        if self.scanned.eligible == 0:
            return "none_eligible"
        if cut:
            return "no_room"
        if self.out.close:
            return "only_close"
        return "all_stated"


_OutOfDate = tuple[str, dict[str, EventFlag] | None, str]


async def _out_of_date_all(org: str, groups: Mapping[str, Sequence[_Memory]]) -> list[_OutOfDate]:
    """`_out_of_date` of each namespace of `groups`, side by side, over one check of the
    caller's reach on the repositories their refs name (`trunk_reach`); when that read or
    check fails, each namespace with its cause."""
    try:
        reach = await trunk_reach(org, list(groups))
    except Exception as e:  # noqa: BLE001 — the out-of-date check must not fail the plan
        cause = _ood_unread(e)
        return [(ns, None, cause) for ns in groups]
    return list(
        await asyncio.gather(
            *(_out_of_date(org, ns, memories, reach.readable) for ns, memories in groups.items())
        )
    )


def _ood_unread(e: Exception) -> str:
    """The cause in words of an out-of-date check that could not be read, noted."""
    degradations.partial(_PLAN, "out_of_date_unread", e)
    return _OOD_CAUSE.get(type(e).__name__, "the check could not be read")


async def _out_of_date(
    org: str, ns: str, memories: Sequence[_Memory], readable: Collection[str]
) -> _OutOfDate:
    """(ns, {memory_id: flag} for the out-of-date memories among `memories`, ""), or
    (ns, None, the cause in words) when the check could not be read. Only refs into the
    code namespaces `readable` (those the caller may read) count, so a caller who may not
    read the repository's code namespace gets no flag."""
    ids = {m.memory_id for m in memories}
    try:
        marked, lower = await marked_memories(
            org,
            ns,
            readable=readable,
            keys=tuple(sorted({m.memory_key for m in memories})),
            # One past what `where` can keep, so the walk never stops early.
            limit=len(ids) + 1,
            # The keys match every identity of the namespace; only these memories count.
            where=lambda head: str(head["mid"]) in ids,
        )
        if lower:  # the refs read came back full: a memory it left out proves nothing
            raise IncompleteRead("over 10,000 event references")
    except Exception as e:  # noqa: BLE001 — the out-of-date check must not fail the plan
        return ns, None, _ood_unread(e)
    return ns, {str(m.head["mid"]): m.flag for m in marked}, ""


def _removal(memory: _Memory, head: MemoryRow | None) -> str:
    """Why a cited line goes, in words, from a fact about its memory; "" when it stays."""
    if head is None or _gone(memory, head):
        return "deleted in Loom"
    if head.status == "rejected":
        return "rejected in Loom"
    if head.status in ("superseded", "duplicate"):
        return "replaced by a newer memory"
    if _expired(head):
        return "expired in Loom"
    if head.sensitivity in (MEDIUM, HIGH):
        return "holds contact or secret details"
    if head.memory_type == "procedural":
        return "is a procedure now; save it as a skill"
    read = _reading(head)
    if read.said_by == "assistant":
        return "no longer a rule a person stated"
    if read.stage == "undecided":
        return "no longer a decided rule"
    if read.refusal:
        return "no longer one line of text"
    if _sensitive_line(read.text, marker_for(memory.memory_id, read.sha)):
        return "holds contact or secret details"
    return ""


def _unit(m: np.ndarray) -> np.ndarray:
    """Rows scaled to length 1; a zero row stays zero."""
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1.0, norms)


def _outcome(out: InstructionsPlanOutput) -> str:
    if out.added:
        return "added"
    if out.edits:
        return "changed"
    return out.reason


async def handle_instructions_plan(input: InstructionsPlanInput) -> InstructionsPlanOutput:
    # The statements a plan runs past its private reads depend on rows the caller is not
    # served: the restricted names check items only when the shadows hold a tagged rule
    # under a set that carries items (`_Planner.name_restricted`).
    request_work.withhold_store_parts()
    # The plan's text lands in a repository file, read by whoever reads the repository,
    # whom no item's check ran for: it reads no row whose label carries items.
    with label_scope.per_item_ceiling(Rows.NONE):
        return await _instructions_plan(input)


async def _instructions_plan(input: InstructionsPlanInput) -> InstructionsPlanOutput:
    tag = normalise_repo(input.repo)
    files = _read_files(input)
    named_ids = _named_ids(input.memory_ids)
    base = hashlib.sha256(files.old_text.encode()).hexdigest() if not files.new_file else ""
    out = InstructionsPlanOutput(repo=tag, target_path=files.target, base_sha256=base)
    namespaces, refused, _ = await resolve_namespaces(
        input.org,
        input.namespaces,
        optional=input.optional_namespaces,
        include_taken_up=input.include_taken_up,
        role=Role.VIEWER,
        op=_PLAN,
    )
    if refused:
        out.reason, out.refused_namespace = "not_readable", refused[0]
    elif not namespaces:
        out.reason = "no_namespace"
    else:
        out.scanned.namespaces = namespaces
        empty = out  # the answer before any pass: each pass fills a copy of its own
        out = await _plan(
            lambda: _Planner(input, tag, namespaces, files, named_ids, empty.model_copy(deep=True))
        )
    # A refused count_only call shows under its reason, as any refused plan does.
    counted = input.count_only and out.reason not in ("not_readable", "no_namespace")
    record_instruction_plan(outcome="counted" if counted else _outcome(out))
    return out


async def _plan(new: Callable[[], _Planner]) -> InstructionsPlanOutput:
    """The answer of the first pass of the plan that is not void (`_pass`), each pass on a
    planner of its own (`new`), so a void one leaves nothing behind. The next pass locates
    again, and its judgement of the label columns forgets the key whose head changed.
    When every pass is void the call is refused, to be sent again."""
    for _ in range(_PASSES):
        answer = await _pass(new())
        if answer is not None:
            return answer
    raise BackendUnavailableError(
        "each pass of the plan read a memory that changed between its two reads; resend the call",
        operation=_PLAN,
    )


async def _pass(p: _Planner) -> InstructionsPlanOutput | None:
    """One pass of the plan's steps in order; None for a void pass (`read_heads`)."""
    await p.locate()
    await p.read_refs()
    await p.forget_unreadable()
    p.index()
    await p.resolve_named()
    p.classify()
    await p.rank()
    p.find_cited()
    if not await p.read_heads():
        return None
    await gather_or_cancel(p.name_restricted(), p.read_moved())
    await p.read_out_of_date()
    p.judge_all()
    p.plan_cited()
    batch = p.select()
    if p.input.count_only:
        return _counted(p, batch)
    ready = await p.drop_close(batch)
    adds, cut = p.fit(ready)
    await p.build(adds, cut)
    return p.out


def _counted(p: _Planner, batch: list[_Rule]) -> InstructionsPlanOutput:
    """The count_only answer: the counts and the reason, no edit and no entry."""
    p.scanned.addable = len(batch)
    return InstructionsPlanOutput(
        repo=p.out.repo,
        target_path=p.out.target_path,
        base_sha256=p.out.base_sha256,
        refused=p.out.refused,
        reason=p._reason(batch, 0),
        scanned=p.scanned,
        unavailable=p.out.unavailable,
    )
