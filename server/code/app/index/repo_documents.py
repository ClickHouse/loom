"""The documents leg of the code ingest pass: a repository's Markdown files as documents.

A repository whose maintainer turned the option on (`code.repo.set_documents`, the
`repo_documents` state row of its trunk code namespace) has one document a Markdown
file its globs select, at `repo-doc:<repo id>:<path>` in that namespace, written by this
module's actor with class `imported`, tagged `source-kind:repo_file` and `repo:<repo id>`,
with a link to the code host from the option's template and the date of the commit that
last changed the path. The pass already holds the tree, so the leg reads no second
clone and no credential.

One comparison brings the tree over. When the head, the option, the entry's deny rules
and the repository id are the ones `repo_documents_head` records, nothing is read.
Otherwise: one `ls_tree_blobs` at the head, the paths the globs select, the stored
documents under the address prefix in keyset pages, and only the files whose blob id or
link differs from the stored one are read and written; a document of this actor whose
path left the tree or the selection is retired. A path the entry's deny rules refuse
(its `exclude` globs, its ignore file, the `.gitattributes` patterns:
`denylist.Denylist.reason`) is not selected, whatever the globs say; the entry's path
prefixes do not narrow the selection, since a README and a docs folder sit outside a
source scope. A document another writer holds at such an address is never overwritten
or retired. The head row is written once the tree is brought over, so a pass its budget
cut repeats the comparison and writes nothing twice; the mirror is a cache, and a
replica that cloned it again compares with the same stored documents.

The documents follow the entry's id, which its remote names. A comparison under
another id than the head row names, or under a row that names none, reads the
addresses of this actor's documents under every other id before its writes. A file it
writes that has such a document, under no legal hold and with no erasure waiting on
it, replaces it: the write counts as one that retires a live document
(`org_quota.retiring`), so an org at its documents limit admits it, and the former
document is retired right after that write, before the next file. Each file so has its
document under the new id before the former one goes, and while each of these
retirements deletes the org holds at most one document more than the pass found. One
that keeps its document (a legal hold placed since the holds were read, holds that
cannot be read, another revision) leaves the org one document higher until the
retirement after the writes, of this comparison or of a later one, can delete it, and
the holds are read again before each later file of the pass. A file whose former
document is under legal hold or has an erasure waiting on it, or whose namespace's
holds or waiting erasures cannot be read, is written as a new document; the
retirement after the writes deletes the former one unless a hold keeps it.

The document under the new id keeps what was set on the one it replaces. The read
before a file's write names the file's former addresses beside its own. The write
holds the address of the former document it names with its own as one claim, and at an
address that holds no live document it reads the former document again under that
claim, stores the sticky columns it then holds (`documents.STICKY_COLUMNS`: its
protection, its hidden-text choice, its check and anchor switches) as they are stored,
and names it as the document the row is built from; one that is no longer the leg's
live document by then gives none. Of several former documents the protected one gives
them, else the one written last. A live document at the address keeps its own, so no
later pass copies onto it. A former document that was under legal hold when the pass
read the namespace's holds, or whose erasure a released hold still owes, gives none:
an erasure leaves a person's name on a held document and replaces it, once the hold is
released, at the held address alone.

After the writes the comparison retires every other document of this actor at a
`repo-doc:` address of the namespace whose id is not the entry's; a file whose address
under the new id another writer holds keeps no document of the leg. A comparison under
another id than the head row names first writes the row with no id, which is never a
short cut: a pass that is cut while a file has documents under two ids, or under the
former one alone, is repeated whatever id the entry holds next.

A retirement names the revision it read: a document at another revision is kept, as
one under legal hold is, and a later comparison retires it if it is still the leg's. A
retirement a legal hold keeps back is recorded once the comparison's retirements are
done, a cut comparison's too: a `store_retired` deferral under the repository's
`repo:<id>` name with the hold numbers, which the retirement queue owns, so the release
leg cancels it once no hold covers the address. The head row then names the
version of the namespace's holds read before the comparison, and the next pass after
they change compares again, which retires a document no hold keeps any more. A
retirement kept because the holds could not be read leaves the head row as it was, so
the next pass compares again.

Off, on an entry that is no longer the repository's trunk, or on one whose remote names
no id, the same comparison runs with nothing selected: it retires the documents the leg
wrote, under every id.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from itertools import batched
from typing import Any

from server.auth import machines
from server.auth.context import current_auth_var
from server.code.app.index import gitrepo
from server.code.app.index.denylist import denylist_for, load_denylist
from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
from server.code.domain.index import repo_documents as docs
from server.code.domain.index.repos import repo_members
from server.core import org_quota
from server.core.ch import get_client
from server.core.errors import HoldsUnreadableError, LegalHoldError, ValidationError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeUpsertInput
from server.knowledge.app import (
    address_copies,
    catalog_tags,
    document_removals,
    legal_holds,
    writes,
)
from server.knowledge.domain import card_tags, convert
from server.knowledge.domain.legal_holds import HoldsUnreadable, repository_record_name
from server.knowledge.domain.removals import RETIREMENT_QUEUE
from server.knowledge.domain.source_controls import new_pass_id
from server.knowledge.domain.sources import DOCUMENTS_BEFORE_GATE, MAX_DOCUMENTS_MIGRATION
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR as ACTOR
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_ingest")

# Stored documents one comparison page reads.
COPIES_PAGE = 1000  # not a setting: a page; any size compares the same documents
# A repository's files that are documents, at most, whatever the documents bound: each
# comparison page reads the stored copies under FINAL from its first address to the end
# of the repository's, so the comparison reads about the square of the documents.
MAX_DOCUMENTS = 200_000  # not a setting: where that comparison stays in a pass's budget
# The documents bound's default in a build before MAX_DOCUMENTS_MIGRATION, which reads it in
# place of a bound above DOCUMENTS_BEFORE_GATE.
DEFAULT_BEFORE_GATE = 50_000  # not a setting: the previous release's default of the bound


async def _documents_bound() -> int | None:
    """How many of a repository's files are documents, at most: the documents bound, held
    to MAX_DOCUMENTS. Each build's pass retires what its own selection leaves out. Until
    every live process runs MAX_DOCUMENTS_MIGRATION, a bound above DOCUMENTS_BEFORE_GATE
    counts as the older build's default, DEFAULT_BEFORE_GATE, so both builds select and
    retire the same files. None when the fleet cannot be read: held to that default, the
    selection would retire every document past it."""
    bound = settings.knowledge_source_max_documents
    if bound > DOCUMENTS_BEFORE_GATE:
        upgraded = await machines.fleet_state(get_client(), MAX_DOCUMENTS_MIGRATION)
        if upgraded is None:
            return None
        if not upgraded:
            return DEFAULT_BEFORE_GATE
    return min(bound, MAX_DOCUMENTS)


@contextlib.contextmanager
def _as_pipeline() -> Iterator[None]:
    """Writes in the block are the leg's own: `ACTOR`, and no end user. A pass that
    `code.refresh` runs carries its caller's token, which would otherwise author them."""
    bound = current_auth_var.set(None)
    try:
        with pipeline_actor(ACTOR):
            yield
    finally:
        current_auth_var.reset(bound)


@dataclasses.dataclass(slots=True)
class _Keeps:
    """The retirements of one comparison a legal hold kept back, each counted once on the
    pass's result as it is kept and recorded by `record` once the comparison's
    retirements are done: a `store_retired` deferral under its repository's `repo:<id>`
    name with the numbers of the holds covering it, owned by the retirement queue, so the
    release leg cancels it once no hold covers the address and a later comparison
    retires the document. The record keeps the leg's actor. `result` also records where
    the comparison was cut."""

    result: CodeIngestResult
    kept: set[str] = dataclasses.field(default_factory=set)  # the addresses a hold kept
    # A retirement kept with the holds unread, at the refusal or at `record`: nothing is
    # recorded for it.
    unread: bool = False

    def hold(self, uri: str) -> None:
        """Count the retirement of `uri` a legal hold refused."""
        if uri not in self.kept:
            self.kept.add(uri)
            self.result.repo_documents_deferred += 1

    async def record(self, cfg: Any) -> None:
        """Record each kept retirement no record names yet, with the holds covering it
        now: one read of the namespace's held set, one read of each repository's
        recorded addresses, and one write per repository and `MAX_ADDRESSES` addresses.
        One no hold covers by now is left to the next comparison, which the holds'
        version starts."""
        if not self.kept:
            return
        page = document_removals.MAX_ADDRESSES
        found: dict[str, tuple[int, ...]] = {}
        try:
            held = await legal_holds.held_set(cfg.org, cfg.namespace)
            for part in batched(sorted(self.kept), page):
                found |= await legal_holds.held_documents(cfg.org, cfg.namespace, part, held=held)
        except HoldsUnreadable:
            self.unread = True
            return
        by_repo: dict[str, list[str]] = {}
        for uri in found:
            by_repo.setdefault(repository_record_name(docs.rid_of(uri)), []).append(uri)
        pass_id = new_pass_id()
        for name, uris in by_repo.items():
            recorded = await document_removals.deferred_uris(
                cfg.org, cfg.namespace, source_name=name
            )
            for part in batched([uri for uri in uris if uri not in recorded], page):
                await document_removals.defer_restorable(
                    cfg.org,
                    cfg.namespace,
                    {uri: found[uri] for uri in part},
                    cause="store_retired",
                    source_name=name,
                    pass_id=pass_id,
                    actor=ACTOR,
                    # The commit's file listing decided it; its size is not recorded.
                    decided=document_removals.decided_for(None, "listing"),
                    change_id=RETIREMENT_QUEUE,
                )


def _is_trunk(cfg: Any) -> bool:
    members = repo_members(cfg.org, cfg.repo)
    return bool(members) and members[0].namespace == cfg.namespace


def _entry_rules(cfg: Any) -> str:
    """The entry's own path deny rules, which the head row's digest covers beside the
    option: a change of either repeats the comparison at an unchanged commit. The ignore
    file's lines and the `.gitattributes` patterns change only with the commit."""
    deny = denylist_for(cfg)
    return json.dumps(
        [
            list(deny.patterns),
            deny.builtin,
            deny.include_contrib,
            list(deny.contrib_paths),
            cfg.ignore_file,
        ]
    )


async def _refusal(cfg: Any, head: str, tree: Mapping[str, str]) -> Callable[[str], str]:
    """Why the entry's deny rules keep a path out of the code index at `head`, '' when
    they take it. The ignore file and `.gitattributes` are read only when the tree
    holds them."""

    async def show(git_dir: str, sha: str, name: str, *, max_bytes: int) -> bytes | None:
        if name not in tree:
            return None
        return await gitrepo.show_file(git_dir, sha, name, max_bytes=max_bytes)

    return (await load_denylist(cfg, head, show)).reason


def _current(
    options: docs.Options, cfg: Any, path: str, blob: str, *, revision: str, link: str, commit: str
) -> bool:
    """Whether a stored document is the file at `blob` under the option's template:
    its revision is the blob id, and its link is the template's value at the commit it
    was read at."""
    wanted = docs.link(options.link_template, branch=cfg.git_branch, path=path, commit=commit)
    return revision == blob and link == (wanted or "")


def _stored(doc: Any) -> dict[str, str]:
    """The revision, link and commit a document row's `metadata` names."""
    try:
        held = json.loads(doc.metadata or "{}")
    except ValueError:
        held = {}
    if not isinstance(held, dict):
        held = {}
    return {
        "revision": str(held.get("source_revision") or ""),
        "link": str(held.get("source_link") or ""),
        "commit": str(held.get("repo_commit") or ""),
    }


async def run(cfg: Any, repo: Any, head: str, budget: PassBudget, result: CodeIngestResult) -> None:
    """The leg for one entry of the pass, under the pass's lease and budget."""
    state = await repo.all_state(cfg.org, cfg.namespace)
    options = docs.parse((state.get(docs.STATE_KEY) or {}).get("detail"))
    if options is None:
        return  # the option was never set here: nothing is read
    # Read whatever the option says: unread entries raise here, before any document is
    # read or retired.
    trunk = _is_trunk(cfg)
    row = state.get(docs.HEAD_KEY) or {}
    was = docs.brought(row.get("value"), row.get("detail"))
    rid = docs.repo_id(cfg.git_remote, cfg.repo)
    on = options.enabled and trunk and bool(rid)  # no id: its files have no address
    target = head if on else ""
    digest = options.digest(_entry_rules(cfg))
    same = (was.head, was.digest, was.repo_id) == (target, digest, rid)
    if same and not was.holds_version:
        return
    # Read before any retirement: a hold released after one kept a document moves it.
    holds = await legal_holds.holds_version(cfg.org, cfg.namespace)
    if same and holds == was.holds_version:
        return  # a hold keeps what the last comparison could not retire
    if was.repo_id is not None and was.repo_id != rid:
        # The documents are about to be under two ids: the row names none until a pass
        # ends, so neither a cut pass nor an id set back meets the short cut.
        pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
        unnamed = dataclasses.replace(was, repo_id=None)
        await repo.set_state(
            cfg.org, cfg.namespace, docs.HEAD_KEY, unnamed.head, detail=unnamed.detail()
        )
    keeps = _Keeps(result)
    counts = await _bring_over(cfg, rid, options, head, on, was.repo_id != rid, budget, keeps)
    # Recorded for a cut comparison too, and before the head row, which names the version
    # of the holds that kept them.
    await keeps.record(cfg)
    if counts is None:
        return
    if await address_copies.owed(cfg.org, cfg.namespace, docs.ADDRESS_ROOT, ACTOR):
        # A page read now would miss the commit that waits, under whichever id it was
        # written: the head stays, and the next pass compares again.
        return
    if keeps.unread:
        return  # a retirement kept with the holds unread: the head stays, as above
    kept, written, left_out, retired = counts
    now = docs.Brought(
        head=target,
        count=kept + written,
        left_out=left_out,
        digest=digest,
        repo_id=rid,
        holds_version=max(holds, 1) if keeps.kept else 0,
    )
    await repo.set_state(cfg.org, cfg.namespace, docs.HEAD_KEY, now.head, detail=now.detail())
    logger.info(
        "code_ingest: documents of %s at %s: %d written, %d retired, %d unchanged, %d left out",
        cfg.label,
        target[:12] or "off",
        written,
        retired,
        kept,
        left_out,
    )


async def _bring_over(
    cfg: Any,
    rid: str,
    options: docs.Options,
    head: str,
    on: bool,
    renamed: bool,
    budget: PassBudget,
    keeps: _Keeps,
) -> tuple[int, int, int, int] | None:
    """Compare the files the option selects at `head` (none when not `on`) with the
    stored documents, write the changed ones and retire the rest: (documents current,
    files written, paths left out, documents retired); None when the budget ended first,
    with the cut recorded on `keeps.result`. `renamed`: the entry's id is not the one the
    head row names."""
    wanted: dict[str, str] = {}
    left_out = 0
    if on:
        bound = await _documents_bound()
        if bound is None:
            # Nothing is selected, compared or retired, and the head stays: the next pass
            # compares again.
            keeps.result.cut(f"{cfg.namespace}:documents@fleet unread", cfg=cfg)
            return None
        tree = await gitrepo.ls_tree_blobs(cfg.git_dir, head)
        refused = await _refusal(cfg, head, tree)
        wanted, left_out = docs.selected(
            {path: blob for path, blob in tree.items() if not refused(path)},
            options.paths,
            bound,
        )
    # An entry with no id has no prefix of its own to compare.
    compared = await _compare(cfg, rid, options, wanted, budget) if rid else (0, {}, [])
    if compared is None:
        keeps.result.cut(f"{cfg.namespace}:documents", cfg=cfg)
        return None
    kept, changed, gone = compared
    retired = 0
    for done, uri in enumerate(gone):
        if budget.exhausted():
            keeps.result.cut(f"{cfg.namespace}:documents@retire {done}/{len(gone)}", cfg=cfg)
            return None
        retired += await _retire(cfg, uri, keeps)
    # The row names the entry's id only once a pass ended: from then on a file has its
    # document under that id or is a new one, so nothing it writes replaces another.
    moved = await _moved(cfg, rid, changed, budget) if changed and renamed else {}
    if moved is None:
        keeps.result.cut(f"{cfg.namespace}:documents", cfg=cfg)
        return None
    brought = await _bring(cfg, rid, options, head, changed, moved, budget, keeps)
    if brought is None:
        return None
    written, replaced = brought
    former = await _retire_former(cfg, rid, budget, keeps)
    if former is None:
        return None
    return kept, written, left_out, retired + replaced + former


async def _moved(
    cfg: Any, rid: str, changed: Mapping[str, str], budget: PassBudget
) -> dict[str, list[str]] | None:
    """The documents a file of `changed` replaces when it is written under `rid`: path
    -> the addresses of the leg's live documents of that path under another id that no
    legal hold covers and no erasure waits on. The addresses are read in keyset pages,
    and the namespace's holds and waiting erasures once for each page that holds an
    address of such a file; with either unread no file replaces a document. None when
    the budget ended before the last page."""
    keep = docs.address_prefix(rid)
    moved: dict[str, list[str]] = {}
    after = ""
    while True:
        if budget.exhausted():
            return None
        uris = await address_copies.outside(
            cfg.org, cfg.namespace, docs.ADDRESS_ROOT, keep, ACTOR, after, COPIES_PAGE
        )
        if ours := [uri for uri in uris if docs.path_of(uri) in changed]:
            for uri in await address_copies.unheld(cfg.org, cfg.namespace, ours):
                moved.setdefault(docs.path_of(uri), []).append(uri)
        if len(uris) < COPIES_PAGE:
            return moved
        after = uris[-1]


async def _bring(
    cfg: Any,
    rid: str,
    options: docs.Options,
    head: str,
    changed: Mapping[str, str],
    moved: Mapping[str, Sequence[str]],
    budget: PassBudget,
    keeps: _Keeps,
) -> tuple[int, int] | None:
    """Write each file of `changed` (path -> blob id), and right after a file's write
    retire the documents `moved` names for its path, the ones it replaces: (how many
    files have their document, how many documents were retired); None when the budget
    ended first, with the cut recorded. A file whose write stored nothing retires
    nothing here. Once one of these retirements kept its document, the holds and the
    waiting erasures are read again for each later file before its write."""
    written = retired = 0
    kept = False
    for i, path in enumerate(changed):
        if budget.exhausted():
            keeps.result.cut(f"{cfg.namespace}:documents@{i}/{len(changed)}", cfg=cfg)
            return None
        former = moved.get(path, ())
        if kept and former:
            # A file whose former document is held by now is a new document: the pass
            # ends above what the org held by at most one document for each hold placed
            # between a file's hold read and its retirement.
            former = await address_copies.unheld(cfg.org, cfg.namespace, former)
        if await _write(cfg, rid, options, head, path, changed[path], former=former, keeps=keeps):
            written += 1
            for uri in former:
                gone = await _retire(cfg, uri, keeps)
                retired += gone
                kept = kept or not gone
    return written, retired


async def _retire_former(cfg: Any, rid: str, budget: PassBudget, keeps: _Keeps) -> int | None:
    """Retire the leg's documents of the namespace at a `repo-doc:` address whose id is
    not `rid`, read in keyset pages: the ones written under an id the entry no longer
    holds, and every one of them for an entry with no id. How many it retired; None
    when the budget ended first, with the cut recorded."""
    keep = docs.address_prefix(rid) if rid else ""
    retired = done = read = 0
    after = ""
    while not budget.exhausted():
        uris = await address_copies.outside(
            cfg.org, cfg.namespace, docs.ADDRESS_ROOT, keep, ACTOR, after, COPIES_PAGE
        )
        read += len(uris)
        for uri in uris:
            if budget.exhausted():
                keeps.result.cut(f"{cfg.namespace}:documents@former {done}/{read}", cfg=cfg)
                return None
            retired += await _retire(cfg, uri, keeps)
            done += 1
        if len(uris) < COPIES_PAGE:
            return retired
        after = uris[-1]
    keeps.result.cut(f"{cfg.namespace}:documents@former {done}/{read}", cfg=cfg)
    return None


async def _compare(
    cfg: Any, rid: str, options: docs.Options, wanted: dict[str, str], budget: PassBudget
) -> tuple[int, dict[str, str], list[str]] | None:
    """The stored documents under the repository's prefix against `wanted` (path ->
    blob id), read in keyset pages: (how many of the leg's documents are current, the
    paths to write with their blob ids in path order, the addresses of the leg's
    documents to retire); None when the budget ended before the last page. A document
    another writer holds is in none of the three."""
    prefix = docs.address_prefix(rid)
    missing = dict(wanted)
    stale: dict[str, str] = {}
    gone: list[str] = []
    kept = 0
    after = ""
    while True:
        if budget.exhausted():
            return None
        copies = await address_copies.page(cfg.org, cfg.namespace, prefix, after, COPIES_PAGE)
        for copy in copies:
            path = copy.source_uri[len(prefix) :]
            blob = missing.pop(path, None)
            if copy.actor != ACTOR:
                continue
            if blob is None:
                gone.append(copy.source_uri)
            elif _current(
                options,
                cfg,
                path,
                blob,
                revision=copy.revision,
                link=copy.link,
                commit=copy.commit,
            ):
                kept += 1
            else:
                stale[path] = blob
        if len(copies) < COPIES_PAGE:
            break
        after = copies[-1].source_uri
    changed = {**missing, **stale}
    return kept, {path: changed[path] for path in sorted(changed)}, gone


def _replaced(found: Mapping[str, Any], former: Sequence[str]) -> Any | None:
    """The document whose settings a file written under a new id keeps, of the rows
    `found` at `former`: the leg's own that holds a protection, else the one written
    last; of several protected ones, the one written last. None when the leg holds
    none of them by now."""
    ours = [found[uri] for uri in former if uri in found and found[uri].actor == ACTOR]
    return max(ours, key=lambda doc: (bool(doc.protected_by), doc.version), default=None)


async def _retire(cfg: Any, uri: str, keeps: _Keeps) -> bool:
    """Retire the document at `uri` when it is still the leg's, at the revision read
    here, with the audit row the transport would have written for `knowledge.delete`.
    A document at another revision is kept, as one a legal hold covers is, whose
    retirement `keeps` counts and records: the leg's one removal record, as a retirement
    writes none."""
    doc = await address_copies.held(cfg.org, cfg.namespace, uri)
    if doc is None or doc.actor != ACTOR:
        return False
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    request = KnowledgeDeleteInput(
        org=cfg.org,
        namespace=cfg.namespace,
        source_uri=uri,
        # No value names a live document at revision 0, which no write numbered.
        expected_revision=doc.revision or None,
    )
    try:
        with _as_pipeline():
            out = await writes.handle_knowledge_delete(
                request, review_route="internal:repo-documents"
            )
        if out.conflict:  # kept; a later pass retires it if it is still the leg's
            logger.info("repo document %s kept: at another revision than the one read", uri)
            return False
        deleted = out.deleted
    except PublicationPending:  # the delete is committed; the delivery worker publishes it
        deleted = True
    except LegalHoldError:  # kept and recorded; a later pass retires it once free
        keeps.hold(uri)
        logger.info("repo document %s kept: legal hold", uri)
        return False
    except HoldsUnreadableError:  # kept, with no hold numbers to record
        keeps.unread = True
        logger.info("repo document %s kept: holds unread", uri)
        return False
    if deleted:
        await audit.emit(
            "knowledge.delete",
            org=cfg.org,
            namespace=cfg.namespace,
            actor=ACTOR,
            subject={"source_uri": uri},
        )
    return deleted


async def _write(
    cfg: Any,
    rid: str,
    options: docs.Options,
    head: str,
    path: str,
    blob: str,
    *,
    former: Sequence[str],
    keeps: _Keeps,
) -> int:
    """Write the file at `path` as its document; 1 when the leg's document of it is
    current afterwards, 0 when the address is another writer's or the file is not a
    document (larger than a source's file bound, empty, or refused by the document
    store). `former`: the addresses of the documents the file replaces, which the
    caller retires right after: the write is admitted whatever the org holds, and at an
    address that holds no live document it stores the settings of one of them
    (`_replaced`). They are read with the file's own address, in one statement."""
    uri = docs.address(rid, path)
    found = await address_copies.held_at(cfg.org, cfg.namespace, [uri, *former])
    doc = found.get(uri)
    if doc is not None:
        if doc.actor != ACTOR:
            return 0  # another writer took the address since the page was read
        if _current(options, cfg, path, blob, **_stored(doc)):
            return 1  # written by a pass the page read did not see yet
    try:
        data = await gitrepo.show_file(
            cfg.git_dir, head, path, max_bytes=settings.knowledge_source_sync_max_file_bytes
        )
    except gitrepo.BlobTooLarge:
        data = None
    text = (data or b"").decode("utf-8", "replace")
    if not text.strip():
        if doc is not None:
            await _retire(cfg, uri, keeps)
        return 0
    last = await gitrepo.last_commit(cfg.git_dir, head, path)
    # The set's card tags beside its own two.
    tags, metadata = card_tags.stamp(
        await catalog_tags.wanted_for_repository(cfg.org, cfg.namespace, rid),
        [docs.KIND_TAG, f"repo:{rid}"],
        uri=uri,
        metadata={
            "source_kind": "repo_file",
            "source_revision": blob,
            "repo_path": path,
            "repo_commit": head,
            # the commit that last changed the file and its author: a mark this revision
            # closes records them
            "repo_commit_changed": last.sha if last else "",
            "repo_commit_author": last.author if last else "",
            "media_type": docs.MEDIA_TYPE,
        },
    )
    request = KnowledgeUpsertInput(
        org=cfg.org,
        namespace=cfg.namespace,
        source_uri=uri,
        content=text,
        title=docs.title_of(path, text),
        description=convert.description_of(text),
        tags=tags,
        metadata=metadata,
        source_link=docs.link(options.link_template, branch=cfg.git_branch, path=path, commit=head),
        source_modified_at=(
            datetime.fromtimestamp(last.time, UTC).isoformat() if last is not None else None
        ),
        source_class="imported",
    )
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    try:
        with (
            _as_pipeline(),
            org_quota.retiring(1 if former else 0),
            contextlib.suppress(PublicationPending),
        ):
            # No caller reads the answer, so the write runs no duplicate read.
            await writes.handle_knowledge_upsert(
                request,
                duplicate_hints=False,
                review_route="internal:repo-documents",
                # A live document at the address keeps its own settings.
                moved_from=_replaced(found, former) if doc is None else None,
            )
    except ValidationError as e:
        logger.warning("code_ingest: %s of %s is not stored as a document: %s", path, cfg.label, e)
        return 0
    return 1
