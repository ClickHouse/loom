"""Wire models of `namespace.set_inherited_ontology`: what a namespace does with a term it
inherits from the seed, apart from editing its fields (namespace.register_ontology)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.identity.api.models_namespace_catalog import (
    SHA256_OR_ABSENT,
    OntologyKind,
    _OntologyEntry,
    _Spelling,
)
from server.identity.domain.ontology_layers import Action
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume


class NamespaceSetInheritedOntologyInput(PerItemInput, AudienceInput):
    """Follow, hide or show a seed term in this namespace, or choose whether memory facts
    use a seed relation; dry_run previews."""

    org: str
    namespace: str
    # Kind of the inherited term.
    kind: OntologyKind
    # Name of the inherited term.
    name: str = Field(min_length=1, max_length=200)
    # follow drops this namespace's copy and keeps its own fields; hide and show turn the
    # term off and on here; the memory-facts actions apply to relations from the seed only,
    # and inherit_memory_facts drops this namespace's own choice so the seed's default
    # (not used) applies again.
    action: Action
    # Digest from the listing; the change is refused when the term changed since.
    if_match_sha256: str | None = Field(default=None, pattern=SHA256_OR_ABSENT)
    # inherited_sha256 from the listing, or 'absent' when it served none; the change is
    # refused when the org changed the term since.
    if_match_inherited_sha256: str | None = Field(default=None, pattern=SHA256_OR_ABSENT)
    # Answer what the change would do, and refuse as the change would, without saving it.
    dry_run: bool = False


class NamespaceSetInheritedOntologyOutput(AudienceEcho):
    org: str
    namespace: str
    # Kind of the term (echoes the request).
    kind: str
    # Name of the term (echoes the request).
    name: str
    # The action asked (echoes the request).
    action: Action
    # The term as list_ontology serves it after the change (with dry_run, as it would).
    entry: _OntologyEntry
    # The term before the change, with its memory-facts use, which an undo sends back.
    previous: _OntologyEntry
    # False when the term already had the asked state (hide on a hidden term), or with
    # dry_run: nothing was stored.
    written: bool
    # What the change does here, in one sentence, with the stored facts it reads
    # differently when they could be counted.
    consequence: str
    # The spellings (aliases, inverse) a memory-facts action starts or stops reading as the
    # relation; empty when the relation is hidden or its use stays as it was.
    folds: list[str] = Field(default_factory=list)
    # True when the change was only previewed (echoes the request).
    dry_run: bool = False


class OntologyVerb(BaseModel):
    # The verb as facts store it (`lemma_relation`): no surface form is kept. Extraction
    # took it from a memory's text.
    stored: Annotated[str, CONTENT]
    # Distinct (subject, object) pairs stated with it.
    facts: int
    # Memories stating it.
    memories: int


class NamespaceOntologyVerbsInput(ReplyResume, PerItemInput, AudienceInput):
    """Verbs stored in this namespace's facts that its vocabulary does not hold, with their
    counts."""

    org: str
    namespace: str
    # At most this many verbs, most memories first; 0 reads nothing.
    limit: int = Field(default=5, ge=0, le=50)
    # Spellings to answer the stored form of in stored_forms, without a read.
    stored_form_of: list[_Spelling] = Field(default_factory=list, max_length=8)


class NamespaceOntologyVerbsOutput(AudienceEcho):
    org: str
    namespace: str
    # Stored verbs no relation of the vocabulary resolves, seen on at least two memories.
    verbs: list[OntologyVerb] = Field(default_factory=list)
    # True when more verbs than `limit` were found.
    truncated: bool = False
    # Each spelling of stored_form_of -> the form a fact written with it is stored as.
    stored_forms: dict[str, str] = Field(default_factory=dict)
    # Why no verb was read: "not_memory" in a namespace that holds no memories' facts.
    skipped: Literal["not_memory"] | None = None
