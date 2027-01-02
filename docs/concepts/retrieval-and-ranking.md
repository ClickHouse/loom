---
description: Loom uses keyword and vector search to rank memories and signals when the results do not support an answer.
---

# Retrieval and ranking

This page explains how `memory.search` finds rows. It runs several retrieval legs over
the namespace at once, fuses their candidates into one pool, ranks the pool by relevance
plus bounded correction terms, and then decides whether the best hit is good enough to
answer from. A weak result is reported as **abstain** ("Loom does not know"), not as the
nearest noise. Request and response fields are in
[search and ask](../features/memory/search-and-ask.md).

![The dashboard's Recall view: each hit's similarity, entity boost and score](../images/dashboard-recall.png)

```mermaid
flowchart LR
    Q["query"] --> P["plan: mode, budget, HyDE"]
    P --> F["fact leg: value + key vectors"]
    P --> L["lexical leg: tokens, stems, BM25"]
    P --> C["verbatim chunks"]
    P --> R["records"]
    P --> S["side legs: summaries, entity boost"]
    P --> G["graph: entity edges, triples"]
    F --> U["fused pool"]
    L --> U
    C --> U
    R --> U
    S --> U
    G --> U
    U --> K["rank: relevance + bounded terms"]
    K --> X["optional reranker"]
    X --> V{"top hit above abstain threshold?"}
    V -- yes --> A["hits"]
    V -- no --> B["abstain + abstain_code"]
```

## The retrieval legs

Each leg answers a failure of the others. A leg that has nothing to add returns
nothing; a leg that errors fails open and the response names it in `degraded`.

| Leg                   | Reads                                                   | Finds what the others miss                                                                                   |
| --------------------- | ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| **Fact, vector**      | `loom.memory_embeddings` value vector (no vector index) | Paraphrases: the question and the stored claim share meaning, not words.                                     |
| **Fact, key axis**    | The same table's `memory_key` vector                    | A question that names the attribute a key encodes. Scores `least(value distance, key distance)`.             |
| **Lexical**           | Lowercased, stemmed and lemmatised excerpts and the key | Exact identifiers, numbers and rare words that embed poorly. Stemming runs in ClickHouse (`stem`).           |
| **BM25**              | Per-token IDF and corpus length roll-ups                | Rare-term weighting for `bm25_hybrid`, with a live tail so new rows count at once.                           |
| **Verbatim chunks**   | `loom.memory_chunks`                                    | A passage of a long `memory.set` value folds onto the row whose value cuts it; a transcript's is a hit.      |
| **Session digests**   | `loom.session_summaries`                                | "What happened in that session"; with digest descent the top digests pull their sessions' best facts in.     |
| **Entity**            | `loom.entity_vectors`, `loom.entity_summaries`          | Rows about an entity the query names, even when the wording differs; not under a session bound.              |
| **Graph**             | `loom.entity_edges`, `loom.entity_triples`              | Rows one hop from the query's entities, and rows carrying a matching (subject, relation, object) triple.     |
| **Records**           | `loom.memory_records`                                   | Typed records whose fields match.                                                                            |
| **Key match**         | Stemmed key parts                                       | A row whose key names exactly the attribute asked for, as a tie-break (`LOOM_MEMORY_SEARCH_KEY_MATCH_MODE`). |
| **Computed evidence** | `loom.derived_facts`, event dates                       | Aggregates ("how many"), date differences and the latest value of an attribute, computed in ClickHouse.      |

**Why so many legs.** A single vector leg misses identifiers and numbers (they embed
poorly), passages deep in a long value (only the first part is embedded), and rows that
name an entity in other words. Each leg is a query over a table Loom already writes, so
adding one costs a statement, not a second system.

**The vector legs scan, with no vector index.** The scan is exact, or, where
[codes-first reads](../architecture/clickhouse.md#vector-storage) apply, a pass over
quantized codes keeps a candidate pool and rescores it at full precision. The fact read
of `bm25_hybrid` is exact wherever its predicate tests a distance in the WHERE. Past
`LOOM_MEMORY_SEARCH_BM25_CODES_MIN_ROWS` a search that reads the namespace whole asks
that test of the nearest rows, and the read is codes first where codes-first reads apply
([search cost per
tenant](../architecture/failure-and-recovery.md#search-cost-per-tenant)).

**The key axis** is on per namespace when its keys are reused (`LOOM_MEMORY_SEARCH_KEY_AXIS=auto`,
threshold `LOOM_MEMORY_SEARCH_KEY_AXIS_AUTO_REUSE_SHARE`): reading two vector columns
costs roughly twice the bytes, and it only helps where keys carry meaning. The share counts
every live row of the namespace, so it decides only for a caller who reads all of them. A
caller bound to its own user or session, a request made for an audience, or a caller whose
labels hide rows of the namespace ranks by the value distance alone.
`retrieval_work.key_axis` names the decision the search took, `off` when any of the
namespaces it searched ranked without the axis; it does not cover the `taken_up_results`
([the key-axis probe](../architecture/labels.md#the-key-axis-probe)).

**Rows a pack never ranks.** The search `context.pack` runs for its memories reads only
rows with no `repo:` tag or with one of the request's repositories (`X-Loom-Repo-Ids`):
the condition is in each leg's statement, beside the hard tag filter, so another
repository's row, or a chunk of it, takes no candidate's place. An undecided row is dropped
after the cut, once its tags, pin and approval are read, so the search is asked for a few
hits more. It counts neither for the confidence nor for the abstain verdict, and no other
row is dropped for repeating it. A digest or a count rests only on memories the pack would
serve (a session digest that repeats any other is withheld), and the legs of the date
difference, the current-state observation and the entity summaries do not run. A chunk of a
session's raw turns is judged by its memory's repository alone, so the turns an undecided or
scoped memory came from can still be printed; a chunk that belongs to no memory stays.
`memory.search` itself ranks both, [lower than the others](#what-is-settled-here-ranks-first)
([what the automatic surfaces leave out](../features/memory/search-and-ask.md#memories-kept-for-one-session-branch-or-person)).

**What a session bound does not read.** A search bounded to a session or to a set of sessions
(`session_id`, `session_ids`, or `read_scope` `own_session`) reads no entity summary and no
entity vector, as neither stores a session to test: it serves no entity summary, and a row's
entity boost counts only the `entity_filter` entities the row carries
([filters and scope](../features/memory/search-and-ask.md#filters-and-scope)).

**Planning and budgets.** `retrieval_budget` (`fast`, `standard`, `deep`) decides which
expensive legs run. Under `standard`, cheap recall runs first and the LLM legs
(HyDE, query decomposition, the iterative retry) spend only when the first pass is
weak, bounded by `LOOM_MEMORY_SEARCH_FALLBACK_MAX_ROUNDS` and
`LOOM_MEMORY_SEARCH_FALLBACK_MAX_WALL_MS`. Under `fast` (or the `fast` recipe) a read
makes no LLM call; it costs embeddings and ClickHouse reads. HyDE embeds an LLM-written
hypothetical answer instead of the question, which closes the gap between how questions
and stored claims are phrased; `hyde=false` forces the raw query.

## Fusion

`search_mode` picks how the fact pool is ordered.

- A request that sets neither `search_mode` nor `recipe` gets the namespace's
  `retrieval_defaults` mode, else `LOOM_MEMORY_SEARCH_DEFAULT_MODE` (`semantic`). The
  wire schema shows `rrf`; the server fills the real default.
- The planner's shape rules apply on top: an identifier in the query takes the lexical
  fusion.
- `recipe` applies a named preset (`fast`, `balanced`, `quality`, `verbatim`, `code`,
  `temporal`, `graph`) and wins over both defaults.

| Mode          | Ordering                                                                               |
| ------------- | -------------------------------------------------------------------------------------- |
| `semantic`    | Cosine similarity and the demotions below: no preference, prior or reinforcement term. |
| `rrf`         | Reciprocal rank fusion of the lexical and semantic orders, `1/(k + rank)` with k = 60. |
| `hybrid`      | `alpha × lexical + (1 − alpha) × cosine`, plus the rank terms.                         |
| `bm25_hybrid` | IDF-weighted BM25 fused with cosine.                                                   |
| `lexical`     | Token overlap on content and key; no vector order.                                     |
| `graph`       | Cosine plus entity-graph signal: one-hop overlap and matched triples.                  |
| `temporal`    | Rows dated within a window of the question's resolved date, cosine within the window.  |
| `related`     | Tag and entity overlap with the request's `tags` / `entity_filter`.                    |

**Why reciprocal rank fusion exists as a mode.** Lexical overlap scores spread over 0 to
1, while cosines from a real embedder sit in a narrow band; a weighted sum of the two
under-weights one of them unless alpha is tuned per corpus. RRF combines ranks, not
scores, so it needs no tuning. Loom also lowers the lexical weight for code- or
path-shaped queries, whose shared path tokens are near-noise
(`server/memory/app/retrieval/fusion.py`, `_rrf_lexical_weight`). A row with no
recorded token overlap takes no lexical term. That includes a fact whose rank
score is only a prior, and a chunk or record whose rank score is cosine or
recency. Equal overlaps share a rank, and equal fused scores then break by
distance, key and the row's namespace, writer and session, so two identical
searches return the same window.

## The rank expression

For the cosine-ordered modes the score of one fact row is relevance plus terms that may
reorder near-ties but are bounded so they cannot outrank relevance
(`server/memory/app/retrieval/fact_rank.py`):

| Term                      | What it adds                                                                                                                                                                                         | Controlled by                                                                                             |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| Similarity                | `1 − cosine distance` of the best vector.                                                                                                                                                            | the embedder                                                                                              |
| Entity boost              | Up to 0.5 × the share of `entity_filter` entities the row carries; entity-vector matches from the query, which a search bounded to a session or a set of sessions does not read.                     | `entity_filter`                                                                                           |
| Recency, chronology, date | A lift on a recency-intent ("latest", "current") or ordering question, and for rows anchored near the asked date.                                                                                    | the query's own cues; the pool-level variant `LOOM_MEMORY_SEARCH_RECENCY_POOL_WEIGHT` defaults to 0 (off) |
| Prior group               | Stored `confidence` × `confidence_weight`, soft tag and category boosts, the preference boost; capped together.                                                                                      | `confidence_weight`, `tags_soft`, `prior_cap` (`LOOM_MEMORY_PRIOR_CAP`)                                   |
| Reinforcement             | Reported use, citations and positive outcomes, decaying with a half-life; a `harm` event takes earned boost back.                                                                                    | `LOOM_MEMORY_SEARCH_REINFORCEMENT_WEIGHT` (0.15), `…_HALF_LIFE_DAYS` (90)                                 |
| Trust                     | `+0.5` asserted or observed, `−0.25` imported, `−1` external, `+1` when attested; times the weight.                                                                                                  | `LOOM_MEMORY_SEARCH_TRUST_WEIGHT` (default 0 = off)                                                       |
| Demotions                 | `demote_tags` sinks a row to the bottom without dropping it; rows labelled `sensitivity:medium` or `:high` are lowered, except when the query asks for a contact detail or a bank account (an IBAN). | `demote_tags`, `LOOM_MEMORY_SEARCH_SENSITIVITY_DEMOTE` (0.1)                                              |

**Being shown is not a rank term.** A row that ranks because it was shown is shown again,
so a recall adds nothing to reinforcement, whatever its count. The same count orders
`memory.list` with `sort_by: "score"`, the most used rows of `memory.stack` and the rules of
`memory.instructions_plan` ([usage
counters](../features/observability/cost-and-usage.md#memory-usage-counters)).

**Pinned is not a rank term.** A pin protects a row from being overwritten
([how a write is judged](memory.md#how-a-write-is-judged)); it does not make it rank
higher. A pinned row takes no reinforcement, and its use moves no other row. A row under a
lock, or attested at its current text, keeps its reinforcement at any age. A fact is
returned because it answers the question.

`personalization="none"` drops every user-derived term (preference, the prior group,
reinforcement) and keeps relevance, so the two rankings can be compared on one server: its
order is the same for every history of use, the rows `include_top_n_unmatched` adds
included. So is the order of `semantic` mode.
`LOOM_MEMORY_SEARCH_SOURCE_CLASS_BOOST_ELIGIBLE` limits which provenance classes may
earn those terms at all: leaving out `extracted` keeps an inference from outranking a
statement on its priors.

**Reranker.** `rerank` on the request, or the namespace's `rerank_endpoint`, sends the
pool to a reranker (`builtin:openai[:model]`, `builtin:cohere[:model]`,
`builtin:local[:alias]`, or the name of an endpoint the operator configured in
`LOOM_RERANK_ENDPOINTS_JSON`; a URL is refused). The pool is widened first
(`LOOM_MEMORY_SEARCH_POOL_MULTIPLIER_RERANK`), because a reranker only reorders what the
first stage surfaced. It fails open and never drops a candidate.

`builtin:local` scores each candidate against the query with a cross-encoder on the
server's CPU: it needs no key and sends no candidate text anywhere, so it is allowed
behind a required inference gateway. Its aliases are `jina-v1-tiny`, the default
(jina-reranker-v1-tiny-en), and `jina-v1-turbo` (jina-reranker-v1-turbo-en), both
Apache-2.0; each reads at most 512 tokens of the query and a candidate's excerpt
together. It scores the first 30 candidates of the pool, or fewer when its time is short
([a short head](../operations/deployment.md#providers)), orders the scored ones by score
(ties in fused order) and keeps the rest after them in fused order. A deployment serves
the aliases `LOOM_LOCAL_RERANKERS` lists (`jina-v1-tiny` by default; empty turns it
off), where the `local-embedder` extra is installed (the image and Loom Lite have it). A
name the server cannot run (an alias it does not serve, or any alias without fastembed)
is refused (422), as is a code or knowledge search default naming one at start. Its
files are pinned by sha256, and only the image carries `jina-v1-tiny`. Any alias whose
files are missing, `jina-v1-tiny` on Loom Lite and a source install and `jina-v1-turbo`
everywhere, is fetched from `huggingface.co` the first time a search names it, where its
model directory is writable and the host is reachable; under the Helm chart's read-only
root filesystem that takes a derived image or a writable directory
([local reranker](../operations/deployment.md#providers)). Searches keep their fused
order until it lands. While a model loads, or when the process's one inference and its
one wait leave a search no turn in time, it keeps its fused order and says so in
`degraded`
([local reranker turns](../architecture/llm-architecture.md#local-reranker-turns)).
The query an inference reads is cut to its first 2,000 characters.

Pass `rerank` when the order of the pool matters more than one more call per search. To
measure that on your own queries, run each query with `rerank` and with `rerank="none"`
(which also turns off a namespace's `rerank_endpoint`), both with `explain=true` and on
the budget you serve (a `fast` or LLM-free read makes no `builtin:openai` call), and
compare the two windows, reading each hit's `score_components` as [Why did this rank
here](#why-did-this-rank-here) explains. No committed run compares the same searches with
and without a reranker ([results](../benchmarks/results.md#longmemeval-s)).

After ranking, the served window is shaped: `duplicate` and `superseded` rows are hidden
unless asked for, at most `LOOM_MEMORY_SEARCH_PER_KEY_CAP` rows per key are kept (a key's
`superseded` rows are counted apart from those that hold), and
`exclude_keys` removes rows the caller already holds. The rows kept of a key are its
best-ranked ones, and with a cap above 1 the newest of the key's rows in the pool is one
of them: when rank alone leaves it out, it takes the place and the `rank_score` of the
key's lowest-ranked kept row, so a key whose value changed across sessions keeps a place
for the latest value the search retrieved. The steps after the cap that drop rows keep a
row placed this way: it is served beside a row with the same text, from a session at its
`diversify` cap, and past `summary_cap`. The cap runs before
the `top_k` cut, so a
place past `top_k` is on a later page and not in the window. Newest is the latest
`valid_at`, else the event date, else `created_at` (a row the entity and date anchor pool
added carries none, and counts as undated without the other two); a key whose rows carry
no date is cut by rank alone. `kinds_first` serves the first
page's rows of the named kinds (their `kind:<name>` tag) ahead of the rest, after every
step that reads rank order, so the window and the abstain and confidence gates are those
of the search without it. A row placed by something other than its rank, or by the
changed-code move, keeps its position. A later page is served in rank order.

### What is settled here ranks first

`memory.search` and `search.query` (the `loom_search` tool) rank three kinds of memory a few
places below the others:

- one nobody decided (`stage=undecided`,
  [stage and speaker](../features/memory/extraction.md#stage-and-speaker));
- one that applies only to another session, branch or person than the request's
  ([scoped memories](../features/memory/search-and-ask.md#memories-kept-for-one-session-branch-or-person));
- one tagged only with other repositories than the request's.

Such a memory moves as one whose
[linked code changed](memory.md#memories-linked-to-code) does: below the next
`LOOM_MEMORY_SEARCH_CODE_CHANGED_PLACES` (3) rows that no mark moves, never below a row
served only as filler. It keeps its label, and `score_components.not_here_places` counts the
places. The confidence and abstain checks have read the rows in relevance order before that.

The request's session is its `X-Loom-Lineage`, else the `session_id` of the search, else the
conversation its client declares (`X-Loom-Conversation-Id`). Its repositories are
`X-Loom-Repo-Ids`, else `X-Loom-Repo`; a request that names none moves no memory for its
repository ([headers](../reference/http-api.md#headers)).

With a small `top_k` the memory that should rise can stand just past the results. So when the
results hold a memory of these kinds, the search ranks the next 3 settled rows of its pool
with them, each at or above the similarity floor and the abstain threshold and none
`superseded`, and cuts the results back to their length. The rows it cuts come first on the
next page.

A search that asks for such memories ranks them as any other:

| The search sends                                                                                | Not ranked lower                              |
| ----------------------------------------------------------------------------------------------- | --------------------------------------------- |
| the tag `decision:proposed` in `tags`                                                           | undecided memories                            |
| a `scope:`, `lineage:`, `branch:` or `person:` tag in `tags`; `include_scoped` (`search.query`) | memories of another session, branch or person |
| a `repo:` tag in `tags`                                                                         | memories of other repositories                |

A search whose answer is a date order moves none. The searches that `context.pack`,
`memory.ask`, `memory.apply` and the other operations make keep their order.

## Abstain

Every search ends with a verdict on its own result. The response carries `abstain`,
`abstain_code` (`no_match`, `below_threshold`, `entity_absent`,
`low_calibrated_confidence`, `page_expired`), a prose `abstain_reason`, a
`retrieval_confidence` and a `retrieval_risk` of `low`, `medium`, `high` or `abstain`.
The codes are defined in [search and ask](../features/memory/search-and-ask.md).

Rows in the window whose own similarity is below the threshold carry
`below_threshold: true`, so a caller that wants "abstain means abstain" per row can
filter on it.

**Where the thresholds come from.** A fixed similarity floor is calibrated for one
embedding model; swap the model and the distribution of cosines shifts, so the same
number starts filtering good hits or stops filtering noise. With
`LOOM_ADAPTIVE_THRESHOLDS` on (the default), a probe at boot embeds three small corpora
and derives every gate from the embedder's own distribution
(`server/memory/app/embedder_calibration.py`):

| Probe corpus          | Gates derived                                                                                   |
| --------------------- | ----------------------------------------------------------------------------------------------- |
| Distractor pairs      | The noise floor (90th percentile + 0.02) and the abstain threshold (floor + 0.05).              |
| Question → fact pairs | The trigger gates: query rewrite, HyDE fallback and rerank skip (10th, 25th, 75th percentiles). |
| Paraphrase pairs      | The write-time conflict and duplicate thresholds (median, 75th percentile).                     |

A per-namespace calibration, when one is stored, overrides the cluster-wide one, and
the `recalibration` worker repeats the probe (`LOOM_RECALIBRATION_INTERVAL_SECONDS`) so
the gates follow a silently revised embedder. `calibration.get` shows which tier is in
force. The scalar settings (`LOOM_MEMORY_SEARCH_MIN_SIMILARITY` 0.22,
`LOOM_MEMORY_SEARCH_ABSTAIN_THRESHOLD` 0.30, `LOOM_MEMORY_SEARCH_HYDE_FALLBACK_THRESHOLD`
0.45, `LOOM_MEMORY_SEARCH_QUERY_REWRITE_THRESHOLD` 0.38) apply to fake embedders, a
failed probe, or adaptivity switched off; in that case you own re-benchmarking after an
embedder change.

**The trade-off.** A floor trades recall for precision. An agent given the five nearest
rows to an off-topic question will use them; an abstain tells it to ask or say it does
not know. A floor set too high hides answers phrased unlike the question. Loom's
position is that an explicit abstain an agent can act on is worth more than a filled
window, and it leaves the caller the choice per read:

- `min_similarity` sets this read's floor;
- `floor_mode` decides what happens to rows under it: `readmit` (default: appended after
  the confident rows, tagged below the floor, so `top_k` is filled), `ids_only` (appended
  with an empty body: the key says a weak match exists without putting its text in
  context) or `drop`.

An empty result from a scope with deferred extraction in flight reports
`pending_extraction`: a save is on its way, so the empty answer is not evidence of
absence.

## Why did this rank here

`explain=true` on `memory.search` attaches `score_components` to each served hit: the
ranking signals, the RRF score and weight when that mode ran, and after a reranker each
row's move (`rerank_from`, `rerank_pos`, `rerank_delta`) and, when the reranker changed
the order, its own fused score (`rank_score_pre_rerank`). A memory whose linked code
changed and that moved down carries how many places (`code_changed_places`; when it
moves is in [memories linked to code](memory.md#memories-linked-to-code)), and one that is
undecided or applies elsewhere carries `not_here_places`. A key's newest
row served in the place of a better-ranked row of that key carries `newest_of_key`, and
`newest_of_key_lift` is how far the place's score is above its own. A replaced fact served
directly behind the fact that replaced it carries `replaced_lift`, how far that place's
score is above its own.
`memory.search_trace` takes the same request and scores the vector leg alone (no fusion, assembly or reranker):
every candidate with its `similarity`, `entity_boost`, `rank_score`, `rank` and the
plane it came from (`source`: `fact` or `chunk`). With
`LOOM_SEARCH_TRACE_LOG_ENABLED=true` every search also appends a row to
`loom.search_trace_log` (returned keys, scores, abstain, risk, latency), readable with
`memory.search_trace_log`, whose empty answer names its reason in `empty_reason`; the
query text is stored only when the namespace consents to text capture. The dashboard's
Recall Lab (`<server>/recall`) shows the rows the Memories list shows for a query:
keyword matches, then `memory.search` hits with their `score_components`.

`memory.ask` retrieves the same way and then writes an answer from a narrower pool; see
[search and ask](../features/memory/search-and-ask.md). The `loom_search` MCP tool (the
`search.query` operation) and `context.pack` search several planes at once; see
[unified search](../features/unified-search.md).

## Limits

- Search reads only vectors of the live embedding model. Rows embedded by another model
  are invisible until `loom reembed` regenerates them.
- Only the first part of a long value is embedded; the chunk leg is what finds a
  passage further in. A value that is really a document belongs in knowledge.
- The abstain gate reads the first cosine in fused order. It skips record scores,
  computed and derived results, and rows placed first by a tier.
  `LOOM_MEMORY_SEARCH_ABSTAIN_TOP_SIM_SCOPE=window` uses the highest cosine among
  the returned rows. When none has a cosine, both modes use the first row's score.
- Calibration derives gates from small built-in probe corpora. A corpus unlike them
  (code, a single narrow domain) may want a per-namespace calibration.

## Related

- [Search and ask](../features/memory/search-and-ask.md): every request field and
  response field.
- [Unified search](../features/unified-search.md): `loom_search` and `context.pack` in
  detail.
- [Entity graph](../features/entity-graph.md): where the entity and graph legs come from.
- [Memory](memory.md): the fields ranking reads (`source_class`, `status`, time).
- [Performance tuning](../guides/performance-tuning.md).
- Operations: [memory](../reference/operations.md#memory),
  [calibration](../reference/operations.md#calibration),
  [context](../reference/operations.md#context). Settings:
  [MemorySearch](../reference/configuration.md#memorysearch),
  [MemoryAsk](../reference/configuration.md#memoryask),
  [Mcp](../reference/configuration.md#mcp).
