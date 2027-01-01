"""memory.instructions_sync: record which memories a repository's instruction files carry.

A client reads the markers in the loaded files of the repository's default branch and sends
them with the commit they were read at. Per namespace the token writes, the server applies a
commit only when it is newer than that namespace's watermark (its `synced` row): a marker it
finds becomes `present`, a stored `present` or `kept` ref whose marker is gone becomes
`declined`, and the watermark moves. Declines, kept marks and undone declines a review sends
apply whatever the commit. Every ref write takes the version `max(now_ms, stored + 1)`, so a
later write always wins, whatever the commit dates say. A watermark row's version is its
commit time in milliseconds, so of two overlapping syncs the newer commit's watermark wins.

A ref is stored under its memory's identity when a sync first records it, a labelled
memory's under its namespace's derived shadow (`naming.shadow_of`), and belongs to the
shadow's target: the namespace a call names, writes, applies a commit in and keeps the
watermark of. It stays under that name when a later write moves the key between the
namespace and its shadow, which keeps the memory's id, and follows the key: its memory is
judged by its version under the ref's name, or under the other name when the version
there is the one a move left (`unserved_refs`). A ref whose memory the request does not
serve, by its label scope or its read scope, is not served: the answer counts it nowhere
and its marker stays unmatched, though the commit still applies to it (`_apply_unread`).
It still holds its id (`_Refs`), so its marker is not looked up and no second ref of the
id is written. A caller who reads another memory of the id, one no served ref of the call
names, sees its marker unmatched where a call without the hidden ref would resolve it, as a
ref of any other namespace already causes. The statements a call runs depend on such refs
(their heads are read, their markers are not looked up and the commit is written to them),
so its answer withholds its store parts. The read of the repository's refs selects those
of the namespaces the call writes, each whole up to a cap of its own, and those of the ids
it names in every namespace, so it runs uncounted in the request, in no statement total.
A namespace whose refs pass the cap is left out of the call (`_read_refs`). A call that
leaves out every namespace resolves nothing: it counts each loaded marker, decline, keep
and undo unmatched, and names the namespaces it tried and could not write as for entries
no namespace of the call resolves (`_unwritable`).

A marker resolves against the stored refs of every namespace of the repository first; only
a marker no ref knows is looked up in `loom.memory`, in the namespaces the call writes. A
memory in a namespace the token cannot write never resolves: it answers as a random marker
does, and only `unwritable_namespaces` may name its namespace to a token that reads it.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
from typing import Any

from server.auth.authz import row_reach
from server.auth.fail_closed import note_answered_unverified
from server.code.domain.index.remote import reference_tag, stored_reference
from server.core import label_scope, request_work
from server.core.ch import op_named, uncounted_in_request
from server.core.ch_params import chunks
from server.core.diagnostics import private_work
from server.core.errors import ValidationError
from server.core.naming import every_key_name, key_names, target_of
from server.identity.app.request_scope import request_narrowed, request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_instructions import (
    InstructionMarker,
    InstructionRef,
    InstructionsSyncInput,
    InstructionsSyncOutput,
)
from server.memory.app import instruction_hide
from server.memory.domain.instruction_lines import NIL_ID, id12, loaded_path, uuid_prefix
from server.memory.domain.labels import left_by_a_move
from server.memory.store import instructions as store
from server.memory.store.instructions import Located, LocateTooBroad, MemoryRef, RefRow
from server.memory.store.reads import guidance_heads, label_heads_by_identity_keys
from server.memory.store.rows import IdentityKey
from server.observability import degradations
from server.operations.base import Role

_SYNC = "memory.instructions_sync"
# Optional and taken-up namespaces are added while fewer than this many are listed.
TAKEN_UP_FILL = 4
# How long the taken-up read may take.
_TAKEN_UP_SECONDS = 0.5  # not a setting: the bound of an additive read
# The namespaces the token writes that a sync naming none records in.
# not a setting: the wire promises at most 16 when `namespaces` is empty
MAX_DEFAULT_NAMESPACES = 16
# not a setting: `unwritable_namespaces` holds at most 4 on the wire
MAX_UNWRITABLE = 4
# A commit time further ahead of the server's clock is refused: a wrong clock would
# otherwise stop every later sync of the repository.
# not a setting: the wire model's `committed_at` promises a day
FUTURE_SLACK_S = 86_400

_REPO_TAG = re.compile(r"^repo:[0-9a-f]{10}$")
# The ref columns a sync compares: a row equal in all of them is not written again.
_COMPARED = ("state", "content_sha8", "path", "declined_sha8", "loaded_by")
# The count of a write the answer counts nowhere (`_apply_unread`).
_UNCOUNTED = ""

Key = tuple[str, str]  # (namespace, memory_id)


def normalise_repo(repo: str) -> str:
    """The repository's `repo:<10 hex>` tag: `repo` itself when it is one, else the tag of
    `repo` as a remote URL (`reference_tag`). Refused (422) when it names no repository;
    the refusal never repeats the value, which may hold a credential."""
    if _REPO_TAG.match(repo):
        return repo
    tag = reference_tag(repo)
    if not _REPO_TAG.match(tag):
        raise ValidationError("repo: send the repository's repo:<id> tag or its remote URL")
    return tag


async def _reaches(org: str, namespace: str, role: Role) -> bool:
    """`row_reach`, failing closed: a refusal that could not be verified is noted and
    answers False."""
    verdict = await row_reach(org, namespace, role)
    if verdict is None:
        note_answered_unverified()
    return bool(verdict)


async def resolve_namespaces(
    org: str,
    named: Sequence[str],
    *,
    optional: Sequence[str] = (),
    include_taken_up: bool,
    role: Role,
    op: str,
) -> tuple[list[str], list[str], list[str]]:
    """(reached, refused, skipped). Each named namespace, in order, is reached at `role` or
    refused. Then, while fewer than `TAKEN_UP_FILL` are reached, each `optional` namespace,
    and with `include_taken_up` and a request not narrowed to one user, each memory namespace
    the caller took up: reached at `role`, or skipped. `skipped` keeps the order tried.
    A write never reaches `*`, which names every namespace a token reaches."""
    reached: list[str] = []
    refused: list[str] = []
    skipped: list[str] = []

    async def reaches(ns: str) -> bool:
        return not (ns == "*" and role >= Role.WRITER) and await _reaches(org, ns, role)

    for ns in dict.fromkeys(named):
        (reached if await reaches(ns) else refused).append(ns)

    async def add_reached(candidates: Iterable[str]) -> None:
        for ns in candidates:
            if len(reached) >= TAKEN_UP_FILL:
                return
            if ns not in reached and ns not in refused and ns not in skipped:
                (reached if await reaches(ns) else skipped).append(ns)

    await add_reached(optional)
    if include_taken_up and reached and not request_narrowed():
        await add_reached(await _taken_up(org, reached[0], op=op))
    return reached, refused, skipped


async def _taken_up(org: str, home: str, *, op: str) -> list[str]:
    """The memory namespaces the caller took up; none when the read fails or runs past
    `_TAKEN_UP_SECONDS`, as memory.for_file reads them."""
    from server.identity.app.namespace_membership import taken_up_memory_namespaces

    try:
        return await asyncio.wait_for(taken_up_memory_namespaces(org, home), _TAKEN_UP_SECONDS)
    except Exception as e:  # noqa: BLE001 — taken-up namespaces only add to the named ones
        degradations.partial(op, "taken_up_unread", e)
        return []


async def _readable(org: str, names: Sequence[str], *, limit: int) -> list[str]:
    """The first `limit` of `names` the token may read, in order; only the first
    `MAX_DEFAULT_NAMESPACES` of `names` are asked. A check that cannot be verified counts as
    not readable."""
    found: list[str] = []
    for ns in names[:MAX_DEFAULT_NAMESPACES]:
        if await _reaches(org, ns, Role.VIEWER):
            found.append(ns)
            if len(found) == limit:
                break
    return found


async def _sync_namespaces(
    input: InstructionsSyncInput,
) -> tuple[list[str] | None, list[str], list[str]]:
    """(written, refused, skipped): the named namespaces as `resolve_namespaces` reaches them
    at WRITER; without names, those the token writes but the soft-deleted ones and a grant
    on the literal `*` (a call that names none never lands in one), or None past
    `MAX_DEFAULT_NAMESPACES`."""
    if input.namespaces:
        return await resolve_namespaces(
            input.org,
            input.namespaces,
            optional=input.optional_namespaces,
            include_taken_up=input.include_taken_up,
            role=Role.WRITER,
            op=_SYNC,
        )
    from server.auth.context import resolve_my_namespaces
    from server.identity.app import namespace_kinds

    deleted = await namespace_kinds.deleted(input.org)
    written: list[str] = []
    for ns in await resolve_my_namespaces(input.org):
        if ns != "*" and ns not in deleted and await _reaches(input.org, ns, Role.WRITER):
            written.append(ns)
            if len(written) > MAX_DEFAULT_NAMESPACES:
                return None, [], []
    return written, [], []


def identity_of(org: str, row: Located | RefRow) -> IdentityKey:
    """The identity key of a located key, or of the memory a ref names, under the name it
    is stored under."""
    return org, row.namespace, row.agent, row.user_id, row.session_id, row.memory_key


async def label_heads(keys: Iterable[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
    """The label head of each identity key, live or deleted, read with no value
    (`label_heads_by_identity_keys` with `include_tombstoned`), one form field of keys at a
    time: under Postgres a call binds them all in one statement."""
    heads: dict[IdentityKey, dict[str, Any]] = {}
    for part in chunks(list(dict.fromkeys(keys))):
        heads |= await label_heads_by_identity_keys(part, include_tombstoned=True)
    return heads


async def unserved_refs(
    org: str, refs: Iterable[RefRow], label: label_scope.LabelScope
) -> set[IdentityKey]:
    """The identity keys of the memories `refs` name that `label` does not serve, as
    `label_scope.admits` renders the locate, each judged where its key lives now. A ref
    stays under the name its key was synced in, and a write that moves the key between
    the namespace and its derived shadow deletes the version there and keeps the id. So a
    key is judged by its head under the name it is stored under, live or deleted, unless
    that head is the version a move left (`labels.left_by_a_move`): then by its head under
    the other name (`naming.key_names`). A live head under the other name that no move left
    is another version of the key, a person's kept version beside its shared one, and
    judges nothing. A key with no head to judge is unserved, since the sync acts on a ref
    on this judgement alone, and so is one whose heads under both names a move left. Both
    names' heads are read in one statement, whatever the first holds."""
    names = {
        key: [(key[0], name, *key[2:]) for name in key_names(key[1])]
        for key in dict.fromkeys(identity_of(org, r) for r in refs)
    }
    heads = await label_heads(n for both in names.values() for n in both)
    out: set[IdentityKey] = set()
    for key, both in names.items():
        judged = heads.get(key)
        if judged is not None and left_by_a_move(judged):
            (other,) = (n for n in both if n != key)
            judged = heads.get(other)
            if judged is not None and left_by_a_move(judged):
                judged = None
        if judged is None or not label_scope.admits(judged, label, table="loom.memory"):
            out.add(key)
    return out


async def _hidden_refs(org: str, refs: Iterable[RefRow], targets: Collection[str]) -> set[Key]:
    """The keys of `refs` of one of `targets` or its derived shadow, watermark rows left out,
    whose memory the request does not serve: outside its read scope (a token bounded to
    one user reads that user's rows alone, `row_in_read_scope`), or left out by its label
    scope over `targets`, judged where its key lives now (`unserved_refs`). A ref of
    another namespace is never one. A read that fails raises."""
    judged = [r for r in refs if r.memory_id != NIL_ID and target_of(r.namespace) in targets]
    if not judged:
        return set()
    scope = request_scope()
    outside = {r.key for r in judged if not row_in_read_scope(scope, r.user_id, r.session_id)}
    inside = [r for r in judged if r.key not in outside]
    if not inside:
        return outside
    label = await label_scope.scope(org, sorted(set(targets)))
    hidden = await unserved_refs(org, inside, label)
    return outside | {r.key for r in inside if identity_of(org, r) in hidden}


class _Refs:
    """The repository's stored refs, found by the 12 hex digits a marker names. A ref of a
    derived shadow is one of its target's. A ref whose memory the request does not serve
    (`hidden`) still holds its id: it counts wherever a marker's id is matched against
    the refs, so a marker of it is never located and no second ref of the id is written,
    and is left out of what the call serves, writes as served or counts."""

    def __init__(
        self, stored: dict[Key, RefRow], namespaces: Sequence[str], hidden: Collection[Key]
    ) -> None:
        self.stored = stored
        self.namespaces = frozenset(namespaces)
        self.hidden = frozenset(hidden)
        # The refs of the namespaces this call writes, their shadows' included, that the
        # request serves.
        self.mine = {
            key: r
            for key, r in stored.items()
            if target_of(key[0]) in self.namespaces and key not in self.hidden
        }
        self._by_id12: dict[str, list[RefRow]] = defaultdict(list)
        for r in stored.values():
            if r.memory_id != NIL_ID:
                self._by_id12[id12(r.memory_id)].append(r)

    def anywhere(self, id12_: str) -> list[RefRow]:
        """The refs of every namespace whose memory id starts with `id12_`, hidden ones
        included."""
        return self._by_id12.get(id12_, [])

    def served(self, id12_: str) -> list[RefRow]:
        """The refs of `anywhere` that are not `hidden`: of the call's namespaces, those the
        request serves, and every ref of another namespace, which is not judged here."""
        return [r for r in self.anywhere(id12_) if r.key not in self.hidden]

    def of_call(self, id12_: str) -> list[RefRow]:
        """The refs of a namespace this call writes, or of its shadow, whose memory id
        starts with `id12_`, hidden ones included."""
        return [r for r in self.anywhere(id12_) if target_of(r.namespace) in self.namespaces]

    def one_mine(self, id12_: str) -> RefRow | None:
        """The one ref of `of_call` the request serves; None for none or several. A hidden
        ref is not counted: beside one served ref it leaves the marker resolving as it
        would without it."""
        mine = [r for r in self.of_call(id12_) if r.key not in self.hidden]
        return mine[0] if len(mine) == 1 else None

    def watermark(self, namespace: str) -> int:
        """The newest default-branch commit time applied in `namespace`, a name a call
        writes, never a shadow; 0 for none."""
        row = self.stored.get((namespace, NIL_ID))
        return row.committed_at if row else 0


async def _resolve(org: str, tag: str, refs: _Refs, id12s: Iterable[str]) -> dict[str, RefRow]:
    """id12 → the memory it names in a namespace this call writes. From the stored refs
    when exactly one ref of those namespaces that the request serves holds it; unmatched
    with no statement when the refs of it sit elsewhere, the served ones are several, or
    each one is hidden; one locate for the ids no stored ref holds."""
    resolved: dict[str, RefRow] = {}
    unknown: list[str] = []
    for p in dict.fromkeys(id12s):
        if not refs.anywhere(p):
            unknown.append(p)
        elif (ref := refs.one_mine(p)) is not None:
            resolved[p] = ref
    if unknown:
        resolved |= await _locate(org, tag, sorted(refs.namespaces), unknown)
    return resolved


async def _locate(org: str, tag: str, namespaces: list[str], id12s: list[str]) -> dict[str, RefRow]:
    """id12 → the memory it names, for the prefixes exactly one key of `namespaces` or of a
    derived shadow of theirs the request reads holds whose head is live, active and still
    tagged for the repository, under the name the key is stored under. None when the
    locate passes its row ceiling: those markers stay unmatched, and the call carries on."""
    try:
        located = await store.locate_repo_keys(
            org, namespaces, tag, scope=request_scope(), prefixes=[uuid_prefix(p) for p in id12s]
        )
    except LocateTooBroad as e:
        degradations.partial(_SYNC, "locate_too_broad", e)
        return {}
    keys = {identity_of(org, r): r for r in located}
    heads = await guidance_heads(list(keys))
    hits: dict[str, list[RefRow]] = defaultdict(list)
    for key, r in keys.items():
        head = heads.get(key)
        if (
            head is not None
            and head.get("tombstoned_at") is None
            and str(head.get("memory_id")) == r.memory_id
            and head.get("status") == "active"
            and tag in (head.get("tags") or ())
        ):
            hits[id12(r.memory_id)].append(
                RefRow(
                    namespace=r.namespace,
                    memory_id=r.memory_id,
                    agent=r.agent,
                    user_id=r.user_id,
                    session_id=r.session_id,
                    memory_key=r.memory_key,
                )
            )
    return {p: found[0] for p, found in hits.items() if len(found) == 1}


class _Writes:
    """The rows one sync writes: one per key, the last write of a key wins. Each names the
    count of the answer it adds to. A ref takes a version above its stored row's; a
    watermark row takes its commit time in milliseconds, so whichever of two overlapping
    syncs lands last, the newer commit's watermark is the one `FINAL` keeps (a namespace
    applies only a commit newer than its watermark, so that version always rises)."""

    def __init__(self, stored: dict[Key, RefRow]) -> None:
        self._stored = stored
        self._now_ms = int(time.time() * 1000)
        self._rows: dict[Key, RefRow] = {}
        self._counts: dict[Key, str] = {}

    def current(self, key: Key) -> RefRow | None:
        """The key's newest row: written by this call, else stored."""
        return self._rows.get(key) or self._stored.get(key)

    def put(self, row: RefRow, count: str) -> None:
        stored = self._stored.get(row.key)
        if row.memory_id == NIL_ID:
            version = row.committed_at * 1000
        else:
            version = max(self._now_ms, stored.version + 1 if stored else 0)
        # A stored name is written as the wire type reads it, as a sent one is: one the
        # type refuses is written as ''.
        self._rows[row.key] = replace(
            row, version=version, repo_name=stored_reference(row.repo_name)
        )
        self._counts[row.key] = count

    def changed(self) -> list[RefRow]:
        """The rows to insert: every watermark row, and each other row that differs from its
        stored one in a compared column."""
        out = []
        for key, row in self._rows.items():
            old = self._stored.get(key)
            if (
                key[1] == NIL_ID
                or old is None
                or any(getattr(old, c) != getattr(row, c) for c in _COMPARED)
            ):
                out.append(row)
        return out

    def counts(self, rows: Iterable[RefRow]) -> Counter[str]:
        return Counter(self._counts[r.key] for r in rows if r.memory_id != NIL_ID)


def _row(
    hit: RefRow,
    *,
    state: str,
    sha8: str,
    path: str,
    carry: RefRow | None,
    input: InstructionsSyncInput,
    at_commit: bool,
    loaded_by: tuple[str, ...] | None = None,
) -> RefRow:
    """A ref of the memory `hit` names at hash `sha8` (the marker's, never the memory's).
    From `carry`, the key's newest row, it keeps `declined_sha8`, and `loaded_by`, the path
    and the repository's name unless given. A carried decline at another hash stays declined
    beside a present or kept row: a rewrite declined before its older line was ever synced
    stays declined once that line is."""
    declined_sha8 = carry.declined_sha8 if carry else ""
    if (
        carry is not None
        and carry.state == "declined"
        and carry.content_sha8
        and state in ("present", "kept")
        and sha8 != carry.content_sha8
    ):
        declined_sha8 = carry.declined_sha8 or carry.content_sha8
    if loaded_by is None:
        loaded_by = carry.loaded_by if carry else ()
    return RefRow(
        namespace=hit.namespace,
        memory_id=hit.memory_id,
        agent=hit.agent,
        user_id=hit.user_id,
        session_id=hit.session_id,
        memory_key=hit.memory_key,
        repo_name=input.repo_name or (carry.repo_name if carry else ""),
        path=path or (carry.path if carry else ""),
        content_sha8=sha8,
        state=state,
        declined_sha8=declined_sha8,
        loaded_by=loaded_by,
        commit=input.commit if at_commit else "",
        committed_at=input.committed_at if at_commit else 0,
    )


def _watermark_row(namespace: str, input: InstructionsSyncInput) -> RefRow:
    return RefRow(
        namespace=namespace,
        memory_id=NIL_ID,
        repo_name=input.repo_name,
        state="synced",
        commit=input.commit,
        committed_at=input.committed_at,
    )


async def handle_instructions_sync(input: InstructionsSyncInput) -> InstructionsSyncOutput:
    # The statements a sync runs depend on refs of memories the caller is not served.
    request_work.withhold_store_parts()
    tag = normalise_repo(input.repo)
    repo_id = tag.removeprefix("repo:")
    if input.committed_at > int(time.time()) + FUTURE_SLACK_S:
        raise ValidationError("commit time is in the future")
    namespaces, refused, skipped = await _sync_namespaces(input)
    if namespaces is None:
        return InstructionsSyncOutput(reason="too_many_namespaces")
    if not namespaces:
        if readable := await _readable(input.org, refused, limit=1):
            return InstructionsSyncOutput(reason="not_writable", refused_namespace=readable[0])
        return InstructionsSyncOutput(reason="no_namespace")

    loaded = [m for m in input.markers if loaded_path(m.path)]
    reviewed = [*input.declined, *input.kept]
    stored, namespaces = await _read_refs(
        input.org, repo_id, namespaces, [*(m.id12 for m in [*loaded, *reviewed]), *input.undeclined]
    )
    if not namespaces:
        # Each namespace passed the cap, so no entry resolved: each counts unmatched, and
        # the namespaces tried that hold one are named as for entries no namespace resolves.
        unwritable = await _unwritable(
            input,
            tag,
            [*refused, *skipped],
            _Refs(stored, [], set()),
            markers=[m.id12 for m in loaded],
            reviewed=[m.id12 for m in reviewed],
            undeclined=list(input.undeclined),
        )
        return InstructionsSyncOutput(
            unmatched=len(loaded) + len(reviewed) + len(input.undeclined),
            unwritable_namespaces=unwritable,
        )
    hidden = await _hidden_refs(input.org, stored.values(), namespaces)
    refs = _Refs(stored, namespaces, hidden)
    applies = {ns for ns in namespaces if input.commit and input.committed_at > refs.watermark(ns)}
    # Markers count only where a namespace's watermark is older than the commit.
    markers = loaded if applies else []
    resolved = await _resolve(input.org, tag, refs, (m.id12 for m in [*markers, *reviewed]))

    unread = [stored[key] for key in hidden]
    writes = _Writes(refs.mine | {r.key: r for r in unread})
    _apply_markers(writes, refs, resolved, markers, applies, input)
    _apply_unread(writes, refs, unread, markers, applies, input)
    _apply_reviews(writes, resolved, input)
    missed_ids = _apply_undeclines(writes, refs, input.undeclined)
    rows = writes.changed()
    if rows:
        await store.insert_refs(input.org, repo_id, rows)
        instruction_hide.forget(input.org)

    missed_markers = [m for m in markers if m.id12 not in resolved]
    missed_reviewed = [m for m in reviewed if m.id12 not in resolved]
    # The loaded markers no namespace of this call resolves, whether or not it applied the
    # commit: with nothing applied, a marker with no single ref here stands in for one,
    # at no statement.
    unresolved = missed_markers if applies else [m for m in loaded if refs.one_mine(m.id12) is None]
    unwritable = await _unwritable(
        input,
        tag,
        [*refused, *skipped],
        refs,
        markers=[m.id12 for m in unresolved],
        reviewed=[m.id12 for m in missed_reviewed],
        undeclined=missed_ids,
    )
    counts = writes.counts(rows)
    outside_loaded = len(input.markers) - len(loaded) if applies else 0
    return InstructionsSyncOutput(
        applied=bool(applies),
        present=counts["present"],
        declined=counts["declined"],
        kept=counts["kept"],
        undeclined=counts["undeclined"],
        unmatched=len(missed_markers) + len(missed_reviewed) + len(missed_ids) + outside_loaded,
        unwritable_namespaces=unwritable,
    )


async def _read_refs(
    org: str, repo_id: str, namespaces: list[str], id12s: Iterable[str]
) -> tuple[dict[Key, RefRow], list[str]]:
    """The repository's refs of the namespaces this call writes and their derived shadows,
    each name whole up to the read's cap, and with `id12s` the refs of every other
    namespace whose memory id is one they name, so a ref there still holds its id
    (`_Refs.anywhere`), and every namespace's watermark row (its all-zero id), which says
    whether a namespace the call could not write synced the commit (`_unwritable`); and the
    namespaces the call goes on with. A namespace whose refs, or its shadow's, pass the
    cap is left out of the call, noted as a partial answer: a sync that missed a ref would
    locate its marker again and write over the ref's decline or keep, or keep a `present`
    ref whose line is gone. The read selects refs of namespaces and rows the caller does
    not read, so it runs uncounted in the request (`ch.uncounted_in_request`): the ledger
    row's counts do not tell them."""
    ids = [uuid_prefix(p) for p in dict.fromkeys(id12s)]
    if ids:
        ids.append(uuid_prefix(id12(NIL_ID)))
    with uncounted_in_request():
        read = await store.refs_for_repo(org, repo_id, every_key_name(namespaces), ids=ids)
    over = [ns for ns in namespaces if not read.over.isdisjoint(key_names(ns))]
    if over:
        degradations.partial(_SYNC, "refs_over_cap", ", ".join(over))
    return read.refs, [ns for ns in namespaces if ns not in over]


def _apply_markers(
    writes: _Writes,
    refs: _Refs,
    resolved: dict[str, RefRow],
    markers: list[InstructionMarker],
    applies: set[str],
    input: InstructionsSyncInput,
) -> None:
    """In each namespace that applies the commit, its derived shadow's refs included: a
    marker found is present (kept stays kept at the same hash), a present or kept ref whose
    marker is gone from the commit is declined, and the watermark moves. A ref whose marker
    the commit holds but that did not resolve (two refs of a restored namespace share its id
    prefix) stays as it is."""
    in_commit = {m.id12 for m in markers}
    seen: dict[Key, InstructionMarker] = {}
    for m in sorted(markers, key=lambda m: m.path):  # the first path wins
        hit = resolved.get(m.id12)
        if hit is not None and target_of(hit.namespace) in applies:
            seen.setdefault(hit.key, m)
    for key, m in seen.items():
        row = _found(resolved[m.id12], m, refs.mine.get(key), input)
        writes.put(row, row.state)
    for key, ref in refs.mine.items():
        if (
            target_of(ref.namespace) in applies
            and ref.state in ("present", "kept")
            and key not in seen
            and id12(ref.memory_id) not in in_commit
        ):
            writes.put(_declined(ref, input), "declined")
    for ns in applies:
        writes.put(_watermark_row(ns, input), "synced")


def _found(
    hit: RefRow, m: InstructionMarker, stored: RefRow | None, input: InstructionsSyncInput
) -> RefRow:
    """The ref of a memory whose marker `m` the commit holds: present at the marker's hash,
    path and loaded_by, or kept when `stored` is kept at that hash."""
    stays_kept = stored is not None and stored.state == "kept" and stored.content_sha8 == m.sha8
    return _row(
        hit,
        state="kept" if stays_kept else "present",
        sha8=m.sha8,
        path=m.path,
        carry=stored,
        input=input,
        at_commit=True,
        loaded_by=tuple(sorted(set(m.loaded_by))),
    )


def _declined(ref: RefRow, input: InstructionsSyncInput) -> RefRow:
    """The ref `ref` declined at the commit: its marker is gone from the files."""
    return _row(
        ref,
        state="declined",
        sha8=ref.content_sha8,
        path=ref.path,
        carry=ref,
        input=input,
        at_commit=True,
    )


def _apply_unread(
    writes: _Writes,
    refs: _Refs,
    unread: list[RefRow],
    markers: list[InstructionMarker],
    applies: set[str],
    input: InstructionsSyncInput,
) -> None:
    """Apply the commit, in each namespace that applies it, to the refs whose memory the
    request does not serve (`unread`), as `_apply_markers` applies it to the others, and
    count it nowhere: the call moves the namespace's watermark past the commit, so a
    reader's sync of it would not apply it. A ref whose marker the commit holds is found
    (`_found`) when it is the one ref of the namespaces of this call with the marker's id
    (`_Refs.of_call`), served or not, while a served ref resolves when it is the only
    served ref of the id (`_Refs.one_mine`); a present or kept ref whose marker the commit
    no longer holds is declined, or it would keep the memory out of every session after
    its line is gone. The answer counts none of it: the ref's marker is unmatched and not
    located, as one whose refs sit in another namespace is (`_resolve`). The statements
    depend on the ref (its identity keys join the head read, the label scope is loaded to
    judge it, its marker is not located, and a write to it runs the insert and its erasure
    check, `store.insert_refs`), so the call withholds its store parts
    (`request_work.withhold_store_parts`)."""
    in_commit = {m.id12 for m in markers}
    first: dict[str, InstructionMarker] = {}
    for m in sorted(markers, key=lambda m: m.path):  # the first path wins
        first.setdefault(m.id12, m)
    for ref in unread:
        p = id12(ref.memory_id)
        if target_of(ref.namespace) not in applies:
            continue
        if p in in_commit:
            if refs.of_call(p) == [ref]:
                writes.put(_found(ref, first[p], ref, input), _UNCOUNTED)
        elif ref.state in ("present", "kept"):
            writes.put(_declined(ref, input), _UNCOUNTED)


def _apply_reviews(
    writes: _Writes, resolved: dict[str, RefRow], input: InstructionsSyncInput
) -> None:
    """Declines and kept marks, whatever the commit. A decline of a memory whose line stays
    (a present or kept row) declines only that hash, beside the row's state: a declined
    rewrite."""
    for m in input.declined:
        hit = resolved.get(m.id12)
        if hit is None:
            continue
        current = writes.current(hit.key)
        if current is not None and current.state in ("present", "kept"):
            writes.put(replace(current, declined_sha8=m.sha8), "declined")
        else:
            row = _row(
                hit,
                state="declined",
                sha8=m.sha8,
                path=m.path,
                carry=current,
                input=input,
                at_commit=False,
            )
            writes.put(row, "declined")
    for m in input.kept:
        hit = resolved.get(m.id12)
        if hit is not None:
            row = _row(
                hit,
                state="kept",
                sha8=m.sha8,
                path=m.path,
                carry=writes.current(hit.key),
                input=input,
                at_commit=False,
            )
            writes.put(row, "kept")


def _apply_undeclines(writes: _Writes, refs: _Refs, undeclined: list[str]) -> list[str]:
    """Undo each decline through its stored ref: a declined row loses its hash (every reader
    skips it), and a declined rewrite is cleared. Returns the ids with no single ref in the
    namespaces of this call, which never resolve any other way."""
    missed: list[str] = []
    for p in undeclined:
        ref = refs.one_mine(p)
        if ref is None:
            missed.append(p)
            continue
        current = writes.current(ref.key)
        assert current is not None  # `ref` is a stored row of this call
        if current.state == "declined":
            writes.put(replace(current, content_sha8="", declined_sha8=""), "undeclined")
        elif current.declined_sha8:
            writes.put(replace(current, declined_sha8=""), "undeclined")
    return missed


async def _unwritable(
    input: InstructionsSyncInput,
    tag: str,
    candidates: list[str],
    refs: _Refs,
    *,
    markers: list[str],
    reviewed: list[str],
    undeclined: list[str],
) -> list[str]:
    """The namespaces this call tried and could not write (`candidates`) that the token
    reads and that hold the memory of an id this call left unresolved, in themselves or in
    their derived shadow, at most `MAX_UNWRITABLE`, in the order tried. A namespace held
    only by a marker counts only while its watermark is older than the commit: a sync of it
    at the commit already applied the markers. A declined, kept or undeclined id always
    counts. An id no namespace tried can hold is left alone, whatever refs it has; once any
    other id is left, the token's reach on the namespaces tried is checked, whatever refs it
    has. A stored ref holds its namespace only where the token reads the namespace and the request
    serves its memory (`_hidden_refs`). A marker's, decline's or keep's id is known by a
    served ref of the call's namespaces, or of a readable namespace this call tried, and is
    located as one no ref knows otherwise, so a ref of a namespace the token does not read
    changes no answer; an undeclined id is never located. A failed read of the refs' heads
    serves none of the refs it was to judge and locates no id one of them knows, noted.
    Writes nothing."""

    def holds(namespace: str, *, by_marker: bool) -> bool:
        target = target_of(namespace)
        return target in candidates and (
            not by_marker or refs.watermark(target) < input.committed_at
        )

    # With no namespace tried older than the commit, no marker can name one, whatever refs
    # its id has; a declined, kept or undeclined id can name any namespace tried.
    if not any(holds(ns, by_marker=True) for ns in candidates):
        markers = []
    if not candidates or not (markers or reviewed or undeclined):
        return []

    # The stored refs that can hold a namespace, and the ids with no served ref of the call
    # whose refs include one of a namespace tried, both judged once the namespaces the token
    # reads are known.
    stored: list[RefRow] = []
    tried_by: list[tuple[str, list[RefRow], list[str]]] = []
    unknown_markers: list[str] = []
    unknown_reviewed: list[str] = []
    for ids, by_marker, unknown in (
        (markers, True, unknown_markers),
        (reviewed, False, unknown_reviewed),
        (undeclined, False, None),
    ):
        for p in ids:
            found = refs.served(p)
            stored += [ref for ref in found if holds(ref.namespace, by_marker=by_marker)]
            if unknown is None or any(target_of(r.namespace) in refs.namespaces for r in found):
                continue
            tried = [r for r in found if target_of(r.namespace) in candidates]
            if tried:
                tried_by.append((p, tried, unknown))
            else:
                unknown.append(p)
    readable = await _readable(input.org, candidates, limit=MAX_DEFAULT_NAMESPACES)
    if not readable:
        return []
    of_readable = [ref for ref in stored if target_of(ref.namespace) in readable]
    judged = {ref.key: ref for ref in of_readable}
    for _, tried, _ in tried_by:
        judged |= {ref.key: ref for ref in tried if target_of(ref.namespace) in readable}
    # The judged refs that know their id: the served ones, or all of them when their heads
    # could not be read, so no ref left unjudged decides whether an id is located.
    knows = set(judged)
    try:
        hidden = await _hidden_refs(input.org, judged.values(), readable)
    except Exception as e:  # noqa: BLE001 — the sync's rows landed; the answer names fewer
        degradations.partial(_SYNC, "unwritable_labels_unread", e)
        hidden = set(judged)
    else:
        knows -= hidden
    for p, tried, unknown in tried_by:
        if not any(ref.key in knows for ref in tried):
            unknown.append(p)
    held = {target_of(ref.namespace) for ref in of_readable if ref.key not in hidden}
    if unknown_markers or unknown_reviewed:
        prefixes = [uuid_prefix(p) for p in dict.fromkeys([*unknown_markers, *unknown_reviewed])]
        try:
            located = await store.locate_repo_keys(
                input.org, readable, tag, scope=request_scope(), prefixes=prefixes
            )
        except LocateTooBroad as e:
            degradations.partial(_SYNC, "locate_too_broad", e)
            located = []
        reviewed_ids = set(unknown_reviewed)
        for r in located:
            if holds(r.namespace, by_marker=id12(r.memory_id) not in reviewed_ids):
                held.add(target_of(r.namespace))
    return [ns for ns in readable if ns in held][:MAX_UNWRITABLE]


async def instruction_refs_of(
    org: str, namespace: str, memory_id: str, sha256: str, *, op: str
) -> list[InstructionRef]:
    """A memory's refs as memory.get and memory.get_by_id show them (`instruction_refs_by_key`
    for one memory, `namespace` the name its row is stored under)."""
    key = (namespace, memory_id)
    return (await instruction_refs_by_key(org, {key: sha256}, op=op)).get(key, [])


async def instruction_refs_by_key(
    org: str, sha256_by_key: dict[Key, str], *, op: str
) -> dict[Key, list[InstructionRef]]:
    """The refs of the memories a read serves, each keyed by (namespace, memory id): the
    name its row is stored under, a derived shadow's included, and its id. A memory's refs
    are those of its id under that name, and those under the other name of its namespace
    only when a move left the version under the ref's own name (`store.refs_for_memories`):
    a ref stays under the name its key was synced in, and a write moves the key between
    the namespace and its shadow with its id. The read serves the row, so its label scope
    already judged the memory. `sha256_by_key` holds each memory's current content hash,
    which tells whether a ref is at it. Empty for an org that never synced, and empty,
    noted, when the read fails: the refs are detail on a read. Both reads run as private
    work with the op alone in their `log_comment` (`ch.op_named`), and what they log is
    logged once they end: whether the org holds a ref is read over every namespace of the
    org, and the refs of the id under both names, those of a version the caller is not
    served too (a person's kept version), so counted they would make the request's
    statements and `Server-Timing` tell refs its caller does not read."""
    if not sha256_by_key:
        return {}
    try:
        with private_work(logs_after=True), op_named():
            if not await instruction_hide.org_has_refs_cached(org):
                return {}
            found = await store.refs_for_memories(org, list(sha256_by_key))
    except Exception as e:  # noqa: BLE001 — the refs are optional detail on a memory read
        degradations.partial(op, "instruction_refs_unread", e)
        return {}
    return {
        key: [_instruction_ref(r, sha256_by_key.get(key, "")[:8]) for r in refs]
        for key, refs in found.items()
    }


def _instruction_ref(r: MemoryRef, sha8: str) -> InstructionRef:
    """One ref as a read shows it; `sha8` is the memory's current hash prefix ('' unknown)."""
    return InstructionRef(
        repo=f"repo:{r.repo_id}",
        repo_name=stored_reference(r.repo_name),
        path=r.path,
        commit=r.commit,
        state=r.state,  # type: ignore[arg-type]  # present | kept | declined
        current=bool(sha8) and r.content_sha8 == sha8,
        rewrite_declined=(bool(sha8) and r.state != "declined" and r.declined_sha8 == sha8),
    )
