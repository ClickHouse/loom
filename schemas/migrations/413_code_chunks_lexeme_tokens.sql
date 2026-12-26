-- code.search's lexical leg (server/code/store/index/search.py) scores a chunk by the query
-- tokens its lexemes hold whole. The writer stores each token of a chunk once, joined by
-- single spaces (server/code/domain/extract/tokenize.py), so the text index on lexemes
-- splits on spaces: a lookup of a token, underscores included, answers whether a chunk
-- holds it, and the leg reads those answers off the index instead of every chunk's lexemes.
-- A column takes one text index, so the splitByNonAlpha index goes first: the drop removes
-- its files from each part, and the add changes metadata only. Inserts and merges build the
-- new index into every new part. Parts written before this file are built out of band with
-- scripts/ops/materialize_partitions.py, never at boot (docs/operations/upgrades.md). Until
-- then the leg reads those parts' lexemes and ops.health's code_text_indexes check warns.
ALTER TABLE loom.code_chunks DROP INDEX IF EXISTS idx_code_chunks_lexemes;

ALTER TABLE loom.code_chunks
    ADD INDEX IF NOT EXISTS idx_code_chunks_lexeme_tokens lexemes
    TYPE text(tokenizer = splitByString) GRANULARITY 100000000;
