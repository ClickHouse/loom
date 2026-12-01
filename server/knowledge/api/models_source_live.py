"""Read a selected resource now through its approved worker."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

_ScopeName = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_ResourceId = Annotated[str, StringConstraints(min_length=1, max_length=2048)]


class KnowledgeSourceLiveInput(BaseModel):
    """Read one selected resource through the caller's current worker connection."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection that owns the source.")
    source: _ScopeName = Field(description="Name of the registered source in the collection.")
    resource_id: _ResourceId = Field(
        repr=False, description="Exact selected resource identifier returned by source setup."
    )


class KnowledgeSourceLiveDocument(BaseModel):
    """The current selected document. It is not written to the index."""

    model_config = ConfigDict(frozen=True)

    source_id: UUID = Field(description="Registered source that served the read.")
    resource_id: str = Field(repr=False, description="The selected resource identifier.")
    uri: str = Field(repr=False, description="Stable source URI to cite; never fetched.")
    source_link: str | None = Field(
        repr=False, description="Upstream display link, when the worker supplied one."
    )
    fetched_at: int = Field(description="Unix seconds when the worker read the document.")
    title: str = Field(repr=False, description="Document title.")
    text: str = Field(repr=False, description="Current document text, up to 4,000,000 bytes.")
    mime_type: str = Field(description="Media type of the text.")


class KnowledgeSourceLiveOutput(BaseModel):
    status: Literal[
        "ok", "denied", "reconnect", "overloaded", "timeout", "unavailable", "unsupported"
    ] = Field(
        description=(
            "One of ok, denied, reconnect, overloaded, timeout, unavailable or unsupported;"
            " only ok carries a document, and only overloaded and timeout are worth"
            " retrying. denied: no current access to this selected resource. reconnect: the"
            " caller's upstream connection must be re-authorized. overloaded: live read"
            " capacity is full. timeout: the read or publication deadline passed."
            " unavailable: the worker or source cannot be reached. unsupported: the"
            " document exceeds the live size limits or the source cannot serve it."
        )
    )
    document: KnowledgeSourceLiveDocument | None = Field(
        default=None, repr=False, description="The document when `status` is `ok`."
    )
