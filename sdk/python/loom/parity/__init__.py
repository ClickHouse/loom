"""The parity replay: measure a Loom deployment against a baseline search system.

A recording holds the baseline's queries and the documents it ranked for each one; an id
map gives each baseline document's Loom address. The replay reads every mapped address
with `knowledge.get` (coverage) and runs every query with `knowledge.search` (recall,
overlap and rank-biased overlap at k, identifier misses and decoys), both at the time the
query was recorded (`known_as_of`), and judges the results against fixed thresholds. With
`op` `search.query` it runs every query through the knowledge section of `search.query`
instead, and both phases read at the present time, with no `known_as_of`. A recording's
check rows compare one figure of a Loom read (links, facet counts, persons, exposure,
named-read rows) with the baseline's, reported beside the gates and never judged.

It runs only under tokens `/v1/whoami` reports as viewers, sends only the reads it names,
writes nothing to the server, and calls no model (every `knowledge.search` sends `rerank:
"none"`; `search.query` takes no reranker, so the server's default reranker ranks each of
its searches, a model call for each query and namespace when that reranker is a model).
Its report holds no query text and no check's links, facet values or named-read rows
unless asked to (`--show-queries`), which writes them as the answers hold them, people's
names or quoted text among them; the persons signal writes counts alone. Every caller,
the bench harness `bench/baseline_replay.py` among them, runs this package, so all gate on
the same numbers. A caller may run a phase of its own once a replay is complete
(`replay.run`'s `after`), and the report carries its block as `judged`: the bench harness
runs its judged phase so. Nothing is re-exported: `import loom` does not load it.
"""
