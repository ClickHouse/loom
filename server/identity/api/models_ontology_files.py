"""Wire models of `namespace.export_ontology`: a namespace's vocabulary as a
`loom-ontology/1` document (docs/features/ontology-files.md)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume

DocumentFormat = Literal["yaml", "json"]


class NamespaceExportOntologyInput(ReplyResume, PerItemInput, AudienceInput):
    """Export this namespace's vocabulary as a loom-ontology/1 YAML or JSON file; code refs
    you cannot read are counted, never named."""

    org: str
    namespace: str
    # The document's format, yaml by default: yaml comments each seed term it follows or
    # copies with the seed's fields at export; json has no comments.
    format: DocumentFormat = "yaml"
    # Add each term's meta (sha256, updated_at, changed_by, source), Loom's version of it,
    # which keeps edits made in Loom when the file comes back; off by default.
    with_meta: bool = False


class ExportPartial(BaseModel):
    # Code refs left out of the document: in repositories you cannot read, or all of a
    # term's when the repository registry could not be read. An apply keeps them.
    code_refs_hidden: int = 0
    # Terms this server cannot read, as kind/name, left out of the document. An apply keeps
    # them.
    unreadable: list[str] = Field(default_factory=list)


class NamespaceExportOntologyOutput(AudienceEcho):
    # The loom-ontology/1 document.
    document: Annotated[str, CONTENT]
    # The document's format, as asked.
    format: DocumentFormat
    # Terms the document holds.
    terms: int
    # What the document leaves out.
    partial: ExportPartial
