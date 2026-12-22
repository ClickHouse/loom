"""The parity replay: measure a Loom deployment against a baseline search system.

A recording holds the baseline's queries and the documents it ranked for each one; an id
map gives each baseline document's Loom address. The replay reads every mapped address
with `knowledge.get` (coverage) and runs every query with `knowledge.search` (recall,
overlap and rank-biased overlap at k, identifier misses and decoys), both at the time the
query was recorded (`known_as_of`), and judges the results against fixed thresholds. With
`op` `search.query` it runs every query through the knowledge section of `search.query`
instead, and both phases read at the present time, with no `known_as_of`.

It runs only under tokens `/v1/whoami` reports as viewers, writes nothing to the server,
calls no model (every `knowledge.search` sends `rerank: "none"`; `search.query` takes no
reranker, so the server's default reranker ranks each of its searches, a model call for
each query and namespace when that reranker is a model), and keeps no query or document
text in its report unless asked to (`--show-queries`, which adds query text only). Every caller,
the bench harness `bench/baseline_replay.py` among them, runs this package, so all gate on
the same numbers. Nothing is re-exported: `import loom` does not load it.
"""
