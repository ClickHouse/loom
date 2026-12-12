"""The postings of loom.chunks: each chunk's term counts and length, one row a term.

`loom.chunk_terms` holds, for a chunk, one *term row* per distinct word of its context
and text, and one *chunk row* (`term = ''`) that carries the chunk's key and writer.
The rows are written by the materialized view `loom.chunk_terms_mv` inside the chunk's
insert. This module holds what the view and every statement on the table share: the
id of a document version, the view's select, and the two kinds of row."""

from __future__ import annotations

from server.core.bm25 import MIN_TERM_LEN

# A term is a word of `MIN_TERM_LEN` to this many bytes: the floor is the one the
# document-frequency views and the query side share. A shorter or longer word is no
# term and still counts in the chunk's length.
TERM_MAX_BYTES = 128  # not a setting: the stored postings hold no longer term

# The two kinds of row of one chunk. A delete removes the term rows first and the chunk
# rows last, so a chunk row stays until its postings are gone.
TERM_ROWS = "term != ''"
CHUNK_ROWS = "term = ''"


def version_id_sql(
    namespace: str = "namespace", source_uri: str = "source_uri", doc_version: str = "doc_version"
) -> str:
    """The id of one version of a document in one namespace, from SQL for its three
    values: the namespace and the address as strings, the version as a UInt64. The
    posting's key holds it in place of the address."""
    return f"sipHash64({namespace}, {source_uri}, {doc_version})"


# The id over the columns of a table that holds the three under their own names.
VERSION_ID_SQL = version_id_sql()

# The chunk's words as the ranked lexical statement splits them.
_WORDS = "arrayConcat(splitByNonAlpha(lowerUTF8(context)), splitByNonAlpha(lowerUTF8(content)))"

# The select of `loom.chunk_terms_mv`. The inner select computes each chunk's (term,
# count) pairs once, so the join carries the pairs and not the word array, and reads the
# chunk's address, version and writer under other names: the outer aliases `source_uri`,
# `doc_version` and `user_id` would otherwise replace them inside the id. The pair
# ('', 0) is last, so a chunk row is written after its term rows. A chunk with no text,
# with no vector, that an erasure stamped, or of an access-list namespace writes nothing.
#
# A word's count is its ordinal at its last occurrence, the one no later occurrence
# follows, so every array is as long as the chunk's words. A lambda that counted each
# distinct word in the array would copy the array once a distinct word: the memory of an
# insert would grow with the square of a chunk's length.
VIEW_SELECT_SQL = f"""SELECT
    org,
    namespace,
    posting.1 AS term,
    {version_id_sql(source_uri="of_source_uri", doc_version="of_doc_version")} AS version_id,
    chunk_idx,
    posting.2 AS term_count,
    doc_len,
    shared,
    if(term = '', of_source_uri, '') AS source_uri,
    if(term = '', of_doc_version, 0) AS doc_version,
    if(term = '', of_user_id, '') AS user_id
FROM
(
    WITH {_WORDS} AS words
    SELECT
        org,
        namespace,
        chunk_idx,
        source_uri AS of_source_uri,
        doc_version AS of_doc_version,
        user_id AS of_user_id,
        toUInt32(length(words)) AS doc_len,
        toUInt8(user_id = '-') AS shared,
        arrayPushBack(
            arrayMap(
                w -> (w.1, toUInt32(w.2)),
                arrayFilter(
                    w -> w.3 = 1 AND length(w.1) BETWEEN {MIN_TERM_LEN} AND {TERM_MAX_BYTES},
                    arrayZip(
                        words,
                        arrayEnumerateUniq(words),
                        arrayReverse(arrayEnumerateUniq(arrayReverse(words)))
                    )
                )
            ),
            ('', toUInt32(0))
        ) AS postings
    FROM loom.chunks
    WHERE content != '' AND embedding_dim > 0 AND doc_superseded_at IS NULL
        AND NOT match(namespace, '^acl-[0-9a-f]{{24}}$')
)
ARRAY JOIN postings AS posting"""
