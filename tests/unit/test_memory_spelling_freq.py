"""The spelling roll-up's refresh view and the statements Python runs over it agree:
the same rows (the default read set), the same words and the same identity, so a
late-row fold or a rebuild writes the counts the view would have written."""

from __future__ import annotations

import re

from server.memory.domain import spelling_rollup_sql
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.query_spelling import (
    MIN_WORD_LEN,
    ROLLUP_WORD_PATTERN,
    WORD_PATTERN,
    spelling_candidates,
)
from server.memory.domain.temporal_sql import SERVED_STATUSES
from tests.unit.schema_ddl import ddl

_IDENTITY = "(toString(agent), user_id, session_id, toString(scope), memory_key)"


def _view_select() -> str:
    """The view's SELECT over the rows, without its sentinel arm."""
    return ddl("memory_spelling_freq_refresh").split("UNION ALL", 1)[0]


def _quoted(sql: str, prefix: str) -> list[str]:
    m = re.search(re.escape(prefix) + r" \(([^)]*)\)", sql)
    assert m, prefix
    return re.findall(r"'([^']*)'", m.group(1))


def test_the_view_counts_the_default_read_set() -> None:
    view = _view_select()
    assert _quoted(view, "status IN") == list(SERVED_STATUSES)
    assert _quoted(view, "memory_type NOT IN") == excluded_from_unfiltered_search()
    assert "(embedding_dim > 0) AND (tombstoned_at IS NULL)" in view


def test_the_python_fold_counts_the_same_rows_words_and_identity() -> None:
    fold = spelling_rollup_sql.fold_sql("org = {org:String}")
    assert _quoted(fold, "status IN") == list(SERVED_STATUSES)
    assert _quoted(fold, "memory_type NOT IN") == excluded_from_unfiltered_search()
    assert "embedding_dim > 0 AND tombstoned_at IS NULL" in fold
    view = _view_select()
    # Both write the pattern as an SQL literal, its backslashes doubled.
    literal = "'" + ROLLUP_WORD_PATTERN.replace("\\", "\\\\") + "'"
    for sql in (view, fold):
        assert f"extractAll(content_excerpt, {literal})" in sql
        assert "lower(spelling) AS word" in sql
        assert f"uniqCombinedState(14)({_IDENTITY})" in " ".join(sql.split())
    # A fold reads each key at its latest version; the view reads new rows as they land.
    assert "FROM loom.memory_embeddings FINAL" in fold
    assert fold.lstrip().startswith(
        "INSERT INTO loom.memory_spelling_freq (org, namespace, word, spelling, rows_state, ts_hwm)"
    )


def test_a_rebuild_folds_a_namespace_in_slices_of_its_keys() -> None:
    # Each statement folds at most SLICE_ROWS rows, so it ends within its deadline, and
    # every version of a key falls in one slice, which FINAL needs.
    rows = spelling_rollup_sql.SLICE_ROWS
    counts = [{"namespace": "small", "n": 3}, {"namespace": "large", "n": 2 * rows + 1}]
    assert spelling_rollup_sql.fold_slices("o", counts) == [
        {"org": "o", "ns": "small", "slices": 1, "slice": 0},
        *({"org": "o", "ns": "large", "slices": 3, "slice": i} for i in range(3)),
    ]
    sql = " ".join(spelling_rollup_sql.SLICE_FOLD_SQL.split())
    assert "WHERE org = {org:String} AND namespace = {ns:String} AND cityHash64(memory_key)" in sql
    assert "FROM loom.memory_embeddings FINAL" in sql
    # The count bounds the rows a fold reads: the same rows, every version.
    assert spelling_rollup_sql._ROWS in spelling_rollup_sql.ROWS_SQL
    assert "FINAL" not in spelling_rollup_sql.ROWS_SQL


def test_the_table_is_read_by_key_in_small_granules() -> None:
    table = ddl("memory_spelling_freq")
    assert "ENGINE = AggregatingMergeTree\nORDER BY (org, namespace, word, spelling)\n" in table
    assert "PARTITION BY" not in table
    assert "index_granularity = 32" in table
    assert "AggregateFunction(uniqCombined(14), Tuple(" in table


def test_the_rollup_words_are_the_words_a_lookup_asks_about() -> None:
    text = "Run DataLakeCatalog, PREWHERE and What; not DATA_DIR, json2, x_json or a3b ab Json"
    words = re.findall(WORD_PATTERN, text)
    asked = {w for w in words if len(w) >= MIN_WORD_LEN and w.isalpha()}
    assert set(re.findall(ROLLUP_WORD_PATTERN, text, re.ASCII)) == asked
    assert asked == {"DataLakeCatalog", "PREWHERE", "What", "Json"}
    # Every word a lookup can ask about is a lowercase roll-up word.
    for w in words:
        for token in spelling_candidates(w, max_words=1):
            assert re.fullmatch(ROLLUP_WORD_PATTERN, token, re.ASCII)
