"""memory.export_evidence / memory.import_evidence — the raw chunks and session
digests behind a namespace, as portable rows."""

from __future__ import annotations

import operator
from typing import Annotated

from pydantic import BaseModel, Field, PrivateAttr, model_validator

from server.core.content_tag import CONTENT
from server.core.read_envelope import Applied, AudienceEcho, AudienceInput
from server.memory.domain.labels import LabelSet
from server.memory.domain.okf_evidence import IMPORT_MAX_ITEMS
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD
from server.operations.reply_shape import ReplyResume


class EvidenceChunk(BaseModel):
    session_id: str
    chunk_index: int = 0
    content: str
    content_sha256: str = ""
    agent: str = ""
    # The end user the chunk was written under ('-' = none). An import keeps it
    # when the importing request names no user and its token is not pinned to one.
    user_id: str = "-"
    parent_memory_key: str = ""
    # memory_chunk_sources links: the memory keys this chunk is evidence for.
    memory_keys: list[str] = Field(default_factory=list, fail_fast=True)
    line_start: int = 0
    line_end: int = 0
    created_at: str = ""
    source_url: str = ""
    # `imported` when an export finds the chunk's text copied from outside Loom, '' for
    # Loom's own, from the rows the chunk is linked to and its source. An import ignores
    # it: it stores every chunk under a source that starts with `okf:` (`source_trace`).
    source_class: str = ""


class EvidenceDigest(BaseModel):
    session_id: str
    summary_text: Annotated[str, CONTENT]
    agent: str = "-"
    user_id: str = "-"
    key_facts: Annotated[list[str], CONTENT] = Field(default_factory=list, fail_fast=True)
    derived_from: list[str] = Field(default_factory=list, fail_fast=True)
    valid_at: str = ""
    created_at: str = ""
    # As `EvidenceChunk.source_class`, from the rows the digest is derived from. An import
    # ignores it: a digest is written only when it repeats those rows' current text.
    source_class: str = ""


class EvidenceEdge(BaseModel):
    """One live typed link of `loom.operator_edges`, once whichever authors hold it: the
    bundle writes it as `relates_to` and the importer re-creates it with memory.link. Under
    `own` it is the caller's row of the link, with that row's fields."""

    from_key: str
    to_key: str
    relation: str
    confidence: float = 1.0
    explanation: Annotated[str, CONTENT] = ""
    created_at: str = ""
    # `imported`: the table keeps no class of the explanation the link's writer gave, so
    # it reads as copied from outside Loom.
    source_class: str = ""


class MemoryExportEvidenceInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # `edges` pages the namespace's live operator_edges.
    kind: str = Field(default="chunks", pattern="^(chunks|digests|edges)$")
    session_id: str = ""  # optional: one session only; "" or "-" = every session
    # Rows per page (1–2000); `has_more` says whether another page follows.
    limit: int = Field(default=500, ge=1, le=2000)
    # The `next_cursor` of the page before, sent with the same `kind`, `session_id` and
    # `include_high`; "" (the default) reads the first page.
    cursor: str = ""
    # Include high chunks and history-held digests. A digest still needs complete,
    # current, eligible source proof; this flag never overrides that requirement.
    include_high: bool = False
    # With `kind: edges`: True lists only the links the caller holds a live row of (one
    # its token's subject authored), each with that row's fields, and leaves out a link
    # only other authors hold. Default False: every live link, once.
    own: bool = False

    @model_validator(mode="after")
    def _own_reads_edges(self) -> MemoryExportEvidenceInput:
        if self.own and self.kind != "edges":
            raise ValueError("own lists the caller's typed links: send it with kind edges")
        return self


class MemoryExportEvidenceOutput(AudienceEcho):
    # `kind: chunks`: live chunks ordered by session then chunk index, each with its links
    # to the rows you read; a chunk of a row you do not read is left out.
    chunks: list[EvidenceChunk] = Field(default_factory=list)
    # `kind: digests`: the latest live digest per session, ordered by session id; a digest
    # of a row you do not read is left out.
    digests: list[EvidenceDigest] = Field(default_factory=list)
    # `kind: edges`: live typed links, ordered by `(from_key, to_key, relation)`, less
    # those that name a row you do not read, or a session (`summary:<session>`, a key no live
    # row holds) whose latest digest is not proved from rows you read.
    edges: list[EvidenceEdge] = Field(default_factory=list)
    # True when more items this export serves exist past this page; a page reads on past
    # the items it leaves out, those it holds back as 'high' included, so when another
    # follows it holds `limit` items.
    has_more: bool = False
    # Pass as `cursor` for the next page; empty on the last page and always for digests.
    next_cursor: str = ""
    # Chunks or digests this page read past and left out as 'high' (see `include_high`). A
    # chunk held back only by a link to a row you do not read is left out uncounted.
    held_high: int = 0
    # True when `edges` holds the caller's own rows alone, as `own` asked. An answer
    # without it lists every author's links.
    own: bool = False
    # The `include_per_item` entry of a page whose label scopes left out rows carrying
    # per-item entries: `left_out` counts the documents of those rows the caller's
    # per-item check admits. Left out when the page counted nothing.
    applied: list[Applied] = Field(default_factory=list, exclude_if=operator.not_)


class MemoryImportEvidenceInput(BaseModel):
    org: str
    namespace: str
    agent: str
    user_id: str = "-"
    # Chunks to re-embed and insert (≤256); empty-content or session-less ones are skipped,
    # one that reads as high is inserted without a vector, and a key cut between
    # two calls' chunks is not found.
    chunks: Annotated[list[EvidenceChunk], LEDGER_WITHHELD] = Field(
        default_factory=list, max_length=IMPORT_MAX_ITEMS
    )
    # Session digests to re-embed and insert (≤256); only exact extractive summaries
    # with complete, currently eligible source proof are written.
    digests: Annotated[list[EvidenceDigest], LEDGER_WITHHELD] = Field(
        default_factory=list, max_length=IMPORT_MAX_ITEMS
    )
    # Stamped into memory_chunks.source_url when the chunk carries none. A source that
    # does not start with `okf:`, as `okf:<file>` does, is stored behind `okf:`.
    source_trace: str = Field(default="okf:import", max_length=512)
    # The label the call's chunks were stored under, for its audit row; None when it
    # computed none (no chunk to write).
    _label: LabelSet | None = PrivateAttr(default=None)


class MemoryImportEvidenceOutput(BaseModel):
    # Rows inserted into `loom.memory_chunks`, those written without a vector included.
    chunks_written: int = 0
    # Chunk-to-memory-key provenance links inserted from the chunks' `memory_keys`.
    links_written: int = 0
    # Rows inserted into `loom.session_summaries`.
    digests_written: int = 0
    # The server embedder the imported rows were re-embedded with.
    embedding_model: str = ""
    # Vector length of the written embeddings; 0 when nothing was embedded (every item
    # read as high, or none was written).
    embedding_dim: int = 0
    # Chunks whose body did not hash to the content_sha256 they arrived with.
    edited: list[str] = Field(default_factory=list)
    # Items not written: empty, unembeddable, refused, or missing eligible source proof.
    skipped: int = 0
    # Of the skipped, those the blacklist could not check: the request's values are too
    # long for its regexes; sent in a smaller request they are checked, unless one is
    # too long alone, which must be shortened.
    unchecked: int = 0
    # Chunks left out because they hold a text a previous deletion refuses, each as
    # `session_id:chunk_index` and counted in `skipped`; two sent chunks can share an id,
    # which is listed once for each one left out.
    forgotten_chunks: list[str] = Field(default_factory=list)
    # Digests left out because they hold a text a previous deletion refuses, each as its
    # `session_id` and counted in `skipped`; two sent digests can share a session id, which
    # is listed once for each one left out.
    forgotten_digests: list[str] = Field(default_factory=list)
