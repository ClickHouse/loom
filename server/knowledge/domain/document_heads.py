"""What a document head keeps under the Postgres authority (storage-authority.md, "Knowledge
documents"): every `loom.documents` column but the text, and the text's size.

A head is what a commit, a read and a lock work from: keys, hashes, names, permissions,
metadata and liveness. The text is read where it is published, from the commit's own
delivery until its publication and from ClickHouse at the head's version after it
(`server.knowledge.store.document_text`), so Postgres keeps no document's text past the
restore horizon. Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core import label_scope
from server.core.seal import SEALED, SealedTable
from server.knowledge.domain.sealed_documents import CONTENT_BYTES, LISTED, key_ref, text_bytes

# The columns of `loom.documents` a head keeps, which a head read serves: keys, names,
# hashes, spans of the original, permissions, metadata and liveness. The pages a source's
# write quoted after the text (`unfurl_json`: each page's URL, time and range) are
# metadata, as the title is: a worker's unchanged check binds them to the row's hash and
# reads no text, a restore writes them back, and a held tombstone keeps them as its head
# does.
HEAD_FIELDS = (
    "org",
    "namespace",
    "source_uri",
    "doc_id",
    "title",
    "tags",
    "metadata",
    "version",
    "superseded_at",
    "ingested_at",
    "content_sha256",
    "blob_path",
    "blob_size",
    "blob_content_type",
    "original_filename",
    "blob_erased_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "revision",
    "format",
    "artifact_sha256",
    "parser",
    "coverage",
    "ingestion_id",
    "access_json",
    "auto_anchors_off",
    "hidden_checked",
    "hidden_visible_by",
    "hidden_visible_at",
    "check_off",
    "protected_by",
    "protected_at",
    "protected_channel",
    "published_by",
    "author_kind",
    "evidence_class",
    *label_scope.HEAD_COLUMNS,
    "unfurl_json",
)

# The text columns of `loom.documents`: the document's text and description, its hidden
# spans and the passages read or shown of them, and the note on its last change. A head
# holds none of them; a delivery and a published copy hold them, the first two sealed.
TEXT_FIELDS = (
    "content",
    "description",
    "hidden_json",
    "hidden_visible",
    "hidden_reviewed",
    "change_note",
)
# Every key of a stored row that holds text: the text columns, and the sealed fields that
# hold `content` and `description` (`sealed_documents.seal_document`).
TEXT_KEYS = (*TEXT_FIELDS, SEALED, LISTED)


def slim_head(row: Mapping[str, Any]) -> dict[str, Any]:
    """A stored row (`pg_documents.encode_row`'s, plain or sealed) as its head keeps it:
    without its text, with the text's size (`CONTENT_BYTES`). A row that already carries
    the size (a sealed row, or one step 0 of the content cutover read) keeps it; any other
    row is measured with `text_bytes`."""
    size = row[CONTENT_BYTES] if CONTENT_BYTES in row else text_bytes(row.get("content"))
    out = {c: v for c, v in row.items() if c not in TEXT_KEYS}
    out[CONTENT_BYTES] = size
    return out


def _slim(row: Mapping[str, Any], _key: bytes) -> dict[str, Any]:
    return slim_head(row)


# The heads among the tables the boot seals (`boot.sealed_tables`), in key order as a commit
# locks them. The boot takes a head that holds text and no ciphertext, as an earlier build
# or the authority copy stored it, and keeps it without its text, as the upgrade's one-time
# step left every head it read (`pg_documents.copy_texts`), and the rewrite after the seal
# leaves no page holding it. A head holding ciphertext is not taken.
HEADS = SealedTable(
    table="knowledge_heads",
    key=(("org", "text"), ("namespace", "text"), ("source_uri", "text")),
    column="row",
    key_ref=key_ref,
    seal=_slim,
    plain=(
        "t.row ?| ARRAY["
        + ", ".join(f"'{k}'" for k in TEXT_KEYS if k != SEALED)
        + f"] AND NOT t.row ? '{SEALED}'"
    ),
)
