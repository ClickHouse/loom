-- Each chunk version's exact lookup keys (`Chunk.keys`: what its blocks define or read), as
-- the keyed HMAC of each under a subkey of the org's speaker key
-- (`content_seal.lookup_key_hmacs`), never the key itself, which the chunk's segment holds
-- sealed (docs/architecture/content-shards.md#postings-and-term-counts). A search naming
-- keys finds the chunks that hold one through the bloom filter, each block of it over 64
-- rows, as `discussion_turns.speaker_keys`' is. A chunk with no keys keeps none, and so
-- does one that holds a held value's placeholder.
ALTER TABLE chunk_terms ADD COLUMN IF NOT EXISTS `keys` Array(String) DEFAULT [];
ALTER TABLE chunk_terms ADD INDEX IF NOT EXISTS keys_bloom keys TYPE bloom_filter(0.01) GRANULARITY 8;
