"""Where a document's text is changed: in Loom, in a repository's file Loom mirrors, at
the source a sync copies, or by uploading a new revision of an ingested file.

Every note that tells an agent how to fix a section, and the refusal of a text write to
a mirrored document, read it from here. Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel

from server.code.domain.index.repo_documents import repo_document_of
from server.core.content_tag import CONTENT
from server.core.ifc import UNTRUSTED_CLASSES
from server.core.naming import target_of
from server.knowledge.domain.code_doc_meta import redraft_command
from server.knowledge.domain.mcp_identity import resource_address
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.domain import prompt_fence

TextOwnerKind = Literal["loom", "repository", "source", "file"]


class TextOwner(BaseModel):
    """Where the document's text is changed."""

    # `loom` (written as text: change it with knowledge.upsert), `repository` (a
    # repository's Markdown file Loom mirrors: edit the file and commit), `source`
    # (synced: fix it at its source; an edit here lasts until the next sync) or `file`
    # (an ingested upload: upload a new revision).
    kind: TextOwnerKind
    # repository: the repository's id (as its `repo:<id>` tag names it), its display name
    # (its trunk code namespace, the name --repo takes), the file's path from the
    # repository root, and the file's link at the code host ('' none).
    repo: str = ""
    repo_name: str = ""
    repo_path: Annotated[str, CONTENT] = ""
    link: str = ""
    # source: the source's name and the document's link at the source ('' none).
    source_name: str = ""
    source_link: str = ""
    # loom: the command that drafts the document again from the code index while its live
    # text is the text Loom drafted; a mark note's fix names it. '' otherwise.
    redraft: str = ""


LOOM_OWNER = TextOwner(kind="loom")
# How a note on a document copied from outside Loom names the file a repository owns its
# text in, in a reply that fences copied text: by the field that holds the path, which the
# reply fences (`prompt_fence.UNTRUSTED_TEXT_FIELDS`), never by the path itself.
FIELD_NAMED_PATH: Final = "the file `text_owner.repo_path` names"


def _text(metadata: Mapping[str, Any], key: str) -> str:
    value = metadata.get(key)
    return value if isinstance(value, str) else ""


def as_noted(owner: TextOwner, source_class: str, *, fenced: bool) -> TextOwner:
    """`owner` as a note on its document words it. In a reply that fences copied text
    (`fenced`: MCP, `ReplyBudget.fences_copied_text`, and the file hook's lines, `noted`),
    for a document copied from outside Loom (`UNTRUSTED_CLASSES`) whose text a repository
    owns, as every mirrored repository document is, its path is `FIELD_NAMED_PATH`, so the
    note repeats no text the document's upstream chose outside a fence. Elsewhere (the
    other reads over HTTP, the SDKs, the dashboard, the CLI) the note names the path,
    which the answer serves as it is beside it. The answer serves `owner`."""
    if not fenced or owner.kind != "repository" or source_class not in UNTRUSTED_CLASSES:
        return owner
    return owner.model_copy(update={"repo_path": FIELD_NAMED_PATH})


@dataclass(frozen=True)
class Noted:
    """A document as the lines Loom words about it name it, and those lines as a reader
    served no `text_owner` beside them reads them: a file hook's printed lines and the
    `rendered` block of `memory.for_file` (`line`, `text`). Built by `noted`, the one place
    that decides whether a reply fences a document's copied text."""

    # The owner and the title the lines name: in a reply that fences copied text, a copied
    # document's repository path by its field (`as_noted`) and no title.
    owner: TextOwner
    title: str
    # Whether the printed lines fence what they print of the document.
    fences: bool
    # What a printed line is followed by, fenced: the title the lines leave out where they
    # would name one (`mark_notes.location` names a repository's file by its path alone),
    # and the repository path. '' for none.
    left_out_title: str
    repo_path: str

    def line(self, line: str, *, titled: bool = False) -> str:
        """`line`, which names the document, as a printed line: when the lines fence the
        document, followed by the title it leaves out (`titled`, the row's own line) and
        by the repository path it names by its field (`named_path`), each fenced on the
        line under a nonce drawn from its text (`prompt_fence.new_nonce`), so the same row
        prints the same line in every block."""
        if not self.fences:
            return line
        title = ""
        if titled and self.left_out_title:
            nonce = prompt_fence.new_nonce(self.left_out_title)
            fenced = prompt_fence.data_on_line("title", self.left_out_title, nonce)
            title = " (title: " + fenced + ")"
        path = named_path(line, self.repo_path, prompt_fence.new_nonce(self.repo_path))
        return line + title + path

    def text(self, text: str) -> str:
        """The document's `text` as printed: fenced as data under a nonce drawn from it
        when the lines fence the document."""
        if not self.fences or not text:
            return text
        return prompt_fence.fence_data("content", text, prompt_fence.new_nonce(text))


def noted(owner: TextOwner, source_class: str, title: str, *, fenced: bool) -> Noted:
    """The document of `owner`, `source_class` and `title` as lines name it in a reply that
    fences copied text (`fenced`: MCP, `ReplyBudget.fences_copied_text`, and the file
    hook's read on every transport, which prints the lines as served) or does not."""
    fences = fenced and source_class in UNTRUSTED_CLASSES
    return Noted(
        owner=as_noted(owner, source_class, fenced=fenced),
        title="" if fences else title,
        fences=fences,
        left_out_title=title if fences and owner.kind != "repository" else "",
        repo_path=owner.repo_path,
    )


def named_path(note: str, repo_path: str, nonce: str | None = None) -> str:
    """What follows a note that names a copied file by its field (`FIELD_NAMED_PATH`) where
    the reader is served no `text_owner`: that field and `repo_path`, fenced on one line
    under `nonce` (one drawn for it when None), as the field is, its links kept
    (`prompt_fence.UNTRUSTED_EXACT_FIELDS`), a line break in it written as a blank before
    it is fenced (`prompt_fence.one_line`); '' when the note names no field or there is
    no path."""
    if not repo_path or FIELD_NAMED_PATH not in note:
        return ""
    fence = nonce or prompt_fence.new_nonce()
    fenced = prompt_fence.fence_block("data", "repo_path", prompt_fence.one_line(repo_path), fence)
    return " (text_owner.repo_path: " + prompt_fence.one_line(fenced) + ")"


def owned_outside_loom(source_uri: str, tags: Sequence[str], actor: str) -> bool:
    """Whether the text of a document is changed outside Loom and copied in, by the first
    two rules of `text_owner`: a repository's own document, or a source's copy."""
    return (
        repo_document_of(source_uri, tags) is not None
        or actor == SYNC_WORKER_ACTOR
        or resource_address(source_uri) is not None
    )


def text_owner(
    *,
    source_uri: str,
    tags: Sequence[str],
    metadata: Mapping[str, Any],
    actor: str,
    fmt: str,
    ingestion_id: str,
    source_link: str,
    repo_names: Mapping[str, str],
    synced_name: str = "",
    namespace: str = "",
    content_sha256: str = "",
) -> TextOwner:
    """Where the text of the document at `source_uri` is changed, by the first rule that
    holds: a repository's own document (`repo-doc:<id>:<path>` tagged as one; `repo_names`
    maps an id to its display name); a source's copy (`synced_name` names the source, the
    sync wrote it, or the address is an MCP worker copy's); an ingested file (`fmt` or
    `ingestion_id` set); else Loom. A synced file also has a format, so the source rule
    comes first. `source_link` is the served link, never the raw metadata value.

    `namespace` and `content_sha256` are the document's: a caller that sends them gets, for
    a document drafted from code whose live text is the drafted text, its redraft command
    in `redraft` (`code_doc_meta.redraft_command`), which names the namespace a write
    names: the target of a document stored in its derived shadow."""
    found = repo_document_of(source_uri, tags)
    if found is not None:
        rid, path = found
        return TextOwner(
            kind="repository",
            repo=rid,
            repo_name=repo_names.get(rid, rid),
            repo_path=_text(metadata, "repo_path") or path,
            link=source_link,
        )
    resource = resource_address(source_uri)
    if synced_name or actor == SYNC_WORKER_ACTOR or resource is not None:
        name = synced_name or _text(metadata, "source_name") or (resource[0] if resource else "")
        return TextOwner(kind="source", source_name=name, source_link=source_link)
    if fmt or ingestion_id:
        return TextOwner(kind="file")
    command = redraft_command(
        source_uri=source_uri,
        namespace=target_of(namespace),
        tags=tags,
        metadata=metadata,
        content_sha256=content_sha256,
        repo_names=repo_names,
    )
    return TextOwner(kind="loom", redraft=command) if command else LOOM_OWNER
