# Search and ask

`memory.search` returns ranked hits for the agent to read. `memory.ask` runs the same
retrieval and has an LLM write an answer grounded in those memories, citing their keys.
Both abstain when memory does not support an answer, and say why in `abstain_code`. This
page owns the abstain codes. The ranking model is in
[retrieval and ranking](../../concepts/retrieval-and-ranking.md); the query path is in
[memory architecture](../../architecture/memory-architecture.md).

Over MCP, agents use the `loom_search` tool, which searches memory, profile, knowledge
and conversations in one call. `memory.search` is not an MCP tool of its own. See
[unified search](../unified-search.md).

## The read operations

| Operation                 | Returns                                                                                                                                                               |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.search`           | Ranked hits with scores, abstain and risk.                                                                                                                            |
| `memory.ask`              | A synthesised, cited answer, or an abstain.                                                                                                                           |
| `memory.search_trace`     | The vector leg of `memory.search`, with a per-hit scoring breakdown (no fusion, assembly or reranker).                                                                |
| `memory.search_trace_log` | Past searches of the namespace: keys and scores returned, abstain, risk, latency.                                                                                     |
| `memory.get`              | One row by exact key: `agent`'s row first, then the user's under any agent, a live row before a retired one. A miss that names no user gets the key's user in `next`. |
| `memory.bulk_get`         | Up to 1,000 keys in one round trip, each as `memory.get` answers it (without `conflict_verdict`); `missing` lists misses.                                             |
| `memory.list`             | Keys, types and the [state of linked code](#code-state) under the identity, by recency or score; at most 1,000 per call.                                              |
| `memory.timeline`         | Rows about an entity, tag set or key prefix, in time order.                                                                                                           |
| `memory.related`          | Rows that share entities with a known key, ranked by overlap.                                                                                                         |
| `memory.recall`           | The raw conversation turns behind the facts. See [below](#memoryrecall).                                                                                              |
| `memory.brief`            | Orientation on a task: an answer, its grounding, unknowns, what to read next.                                                                                         |

All are viewer ops. Reads default to `agent="*"` (every author in the namespace):
membership is the read boundary, and `agent` records authorship. Pass `agent` only to
narrow to one author. When a `memory.search` narrowed that way abstains, its
`abstain_reason` names the agent, with or without a time field.

### Code state

A row of `memory.list`, `memory.get`, `memory.bulk_get` or `memory.get_by_id` that is
[linked to code](../../concepts/memory.md#memories-linked-to-code) carries `code_state`, the
state of that code as last indexed: `fresh`, `moved`, `changed`, `unresolved` or `missing`,
the worst of its links. When the code changed, was not found again or is gone,
`changed_since` names the commit. A row with no link, or with links only in repositories the
caller may not read, carries neither field. `changed`, `unresolved` and `missing` ask the
reader to check the code before acting on the memory.

`memory.get` also names code that the linked code calls or reads and that changed since the
memory was written, in `dependencies_changed`, with a sentence for the reader in
`dependencies_note`. The other three reads leave it out.

`known_version` on `memory.list` compares the memories, not their code: an `unchanged`
answer reads no link. When the links cannot be read in time, the rows come without a state
and `degraded` holds `<op>: code_links_dropped`, for example
`memory.list: code_links_dropped`.

## `memory.search`

### What a hit carries

| Field                                           | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `memory_key`, `content_excerpt`                 | The row and the text it matched on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `similarity`                                    | Cosine to the query in [0, 1]. Threshold on this; no boost is added to it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `rank_score`                                    | The score the list is sorted by: the fused score, under `rrf` a reciprocal-rank sum (about 0.03). After a reranker that changed the order it is the pool's score for the rank the row now holds (above 1.0 where the pool's own was, as a parent-boosted chunk's can be), and its own fused score is `score_components.rank_score_pre_rerank`; a kept order leaves every row its own score. A row moved down because its linked code changed scores between its new neighbours (a decision `loom_search` merges in keeps its own score). A key's newest row in a better-ranked row's place scores as that place (`score_components.newest_of_key`), above its own by `newest_of_key_lift`. |
| `below_threshold`                               | Under the similarity floor but kept (`floor_mode="readmit"`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `source`                                        | `fact` (memory embeddings), `chunk` (a passage of a long value) or `summary` (a session digest).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `parent_memory_key`                             | For a chunk, the memory it belongs to.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `status`, `superseded_by`                       | Lifecycle state; a superseded row served on request names its successor.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `source_class`, `verified`                      | How the content entered memory, and whether a live attestation stands.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `valid_at`, `created_at`                        | Validity time and record time.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `score_components`                              | The main ranking terms, served under `explain=true` only (`foreign=1.0` marks a hit from another namespace).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `namespace`                                     | The source namespace on a cross-namespace search.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `fact_scope`, `fact_branch`, `fact_scope_label` | Where a memory kept for one session, branch or person applies, its branch, and the label a line prints ([scoped memories](#memories-kept-for-one-session-branch-or-person)); absent on a row that applies everywhere.                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `fact_scope_ended`                              | A session memory whose session idled, or a branch memory written before its branch merged ([scoped memories](#memories-kept-for-one-session-branch-or-person)); absent otherwise.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `contradicted_by_user`                          | The date of the newest user correction that marks the hit as said to be wrong ([marked memories](user-corrections.md#marked-memories)); `""` when nothing marks it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `names_replaced`, `names_replaced_more`         | What the hit names that a decision was about, when that decision was replaced or set aside since: the newest one, and how many more there are ([a name a replaced decision was about](history-and-provenance.md#a-name-a-replaced-decision-was-about)); absent otherwise. It moves no hit.                                                                                                                                                                                                                                                                                                                                                                                                 |

The response adds `abstain`, `abstain_code`, `retrieval_risk`, `candidates_total`,
`namespaces_searched`, `pending_extraction`, `degraded` and `next`.

### Modes and recipes

`search_mode` picks the fusion:

| Mode          | Ranks by                                         |
| ------------- | ------------------------------------------------ |
| `semantic`    | Cosine only. The server default.                 |
| `rrf`         | Reciprocal-rank fusion of lexical and semantic.  |
| `lexical`     | Token overlap only (identifiers, exact phrases). |
| `hybrid`      | `alpha` × lexical + (1 − `alpha`) × cosine.      |
| `bm25_hybrid` | IDF-weighted BM25 fused with cosine.             |
| `graph`       | Entity-edge expansion plus triple-match boosts.  |
| `related`     | Facet overlap (tags and `entity_filter`).        |
| `temporal`    | Date-aware ordering.                             |

The lexical arm (`lexical`, `hybrid`, `rrf`) scores the lemmas of the query's words in
ASCII letters and, as written, its words with a letter or digit outside ASCII, such as
Korean or Cyrillic words. Chinese, Japanese, Thai, Lao, Khmer and Myanmar text is split
into words with ICU's dictionaries, as the term statistics split the stored text, and
every word of such a run is scored, a Latin word written against it (`使用ClickHouse`)
included; `bm25_hybrid` and the lexical candidate pool take those words too. A word
written inside a sentence of these scripts is matched inside the memory's text, so `研究`
finds `这项研究将在明年发表。` ([the word split](../../architecture/clickhouse.md#the-word-split)).
A Latin word alone is not matched as a word of a memory that writes it against such text
with no space: `ClickHouse` does not find `使用ClickHouse存储` in `lexical` mode. A query
with none of those words is matched as one phrase.

A request that sets neither `search_mode` nor `recipe` gets the namespace's
`retrieval_defaults.search_mode`, else `LOOM_MEMORY_SEARCH_DEFAULT_MODE` (`semantic`).
The Python SDK's `search` always sends `search_mode` (default `rrf`), so the server
default applies to HTTP and MCP callers that leave it out.

`recipe` is a named preset. It fills only fields the caller left unset, so
`{"recipe": "quality", "hyde": false}` runs without HyDE:

| Recipe     | Sets                                                       |
| ---------- | ---------------------------------------------------------- |
| `fast`     | `semantic`, no HyDE, no unmatched candidates.              |
| `balanced` | `rrf`, no HyDE.                                            |
| `quality`  | `bm25_hybrid`, HyDE allowed, at least 50 extra candidates. |
| `verbatim` | `lexical`, `alpha` 0.85.                                   |
| `code`     | `bm25_hybrid`, `alpha` 0.75.                               |
| `temporal` | `temporal`.                                                |
| `graph`    | `graph`.                                                   |

`retrieval_budget` (`fast`, `standard`, `deep`) sets the cost. `standard` runs cheap
recall first and adds the LLM, graph and rerank legs only when the planner or a
weak-result fallback calls for them. `fast`, like the `fast` recipe, makes no LLM call,
whichever field asks for one: no HyDE, graph triples, retry judge or `builtin:openai`
rerank. A count or sum question still gets its computed answer when the
query parser reads its intent, matched on the predicate without LLM synonyms; when the
parser cannot, the search answers from recall alone. It also runs no set-expansion legs (the
extra vector legs a question naming a collective noun, such as "siblings", gets for its
instance phrases). `context.pack` runs its memory search the same way in every mode, keeping
its recipe's planes.

A computed count or sum (`derived_aggregate`) covers live memories only. The amounts and
dates a memory was written with stop counting, and leave the listed items, once the
memory is deleted, retired, expired, past its `valid_to` or marked `high`, and they count
again after `memory.restore`. When no live memory is left behind the answer, the search
answers as if those memories had never been written: it returns no computed answer and
serves its other results. A question that names a category is the exception. When the
predicate has live memories in other categories, the search computes over those and marks
the answer `[category filter broadened]`. A revised memory is live: the amounts written
with the value it replaced still count beside those of its current value. Each listed
item names the memory it was read from (`memory_key`), and the row that carries the
answer in `results` names the memories of the items it prints and, for a sum, of the item
its unit was read from (`derived_from`).

`LOOM_READS_LLM_FREE=true` applies the same rule to every search, whatever its recipe or budget, and
to every other read: a search also skips the spelling-fix embedding and runs no
namespace reranker (a reranker is a model call, so only one the request names runs, and never
`builtin:openai`), `memory.ask` answers 409 `READS_LLM_FREE` unless it asks with
`allow_synthesis=false`, and `memory.brief` returns its evidence with no answer
([LLM-free reads](../../architecture/llm-architecture.md#llm-free-reads)). Under
`LOOM_LLM_PROVIDER=none` a search makes no LLM call either, and keeps its embedding legs
and any reranker that is not an LLM.

### Filters and scope

| Field                                                          | Effect                                                                                                                                                                                                                                                       |
| -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `memory_type`                                                  | One type. Unset: every searchable type except `reflection`, which only an explicit filter returns.                                                                                                                                                           |
| `tags` / `tags_every` / `tags_soft`                            | Rows carrying any one of the tags, or every one with `tags_every`; with `tags_soft`, a boost (`tag_boost`) instead, which `tags_every` cannot take (422).                                                                                                    |
| `exclude_tags`                                                 | Up to 64 tags: a row carrying any of them is not served, under `tags_soft` too, and the window fills from the other rows. A shared copy carries no tags and stays.                                                                                           |
| `category` / `category_soft`                                   | The same for a registered category.                                                                                                                                                                                                                          |
| `demote_tags`                                                  | Sinks matching rows to the bottom without dropping them.                                                                                                                                                                                                     |
| `entity_filter`                                                | Rows naming these entities.                                                                                                                                                                                                                                  |
| `user_id`, `session_id`, `run_id`                              | Narrow to one end user, session or run; `-` means no filter.                                                                                                                                                                                                 |
| `seq`                                                          | Keep only rows stored at this position.                                                                                                                                                                                                                      |
| `seq_from`, `seq_to`                                           | Keep rows whose position is inside these inclusive bounds.                                                                                                                                                                                                   |
| `near_seq`, `window`                                           | Keep rows within `window` positions (1 when omitted) of `near_seq` that share its user, session, run and source. `window` without `near_seq` is refused (422).                                                                                               |
| `read_scope`                                                   | `own_user` or `own_session`. A token's `read_scope` claim is a ceiling a request can only narrow.                                                                                                                                                            |
| `namespace_scope`                                              | `this` (default), `all_mine` (the caller's own namespaces too, up to the fan-out cap; the rest in `namespaces_skipped`) or `taken_up` (below).                                                                                                               |
| `exclude_keys`                                                 | Up to 200 keys the caller already holds, removed before the window is cut.                                                                                                                                                                                   |
| `kinds_first`                                                  | Up to 16 kinds (a row's `kind:<name>` tag) whose rows are served ahead of the rest on the first page, each group in rank order ([kinds](#kinds)).                                                                                                            |
| `include_duplicates`, `include_superseded`, `include_proposed` | Serve rows the default hides ([replaced facts](#replaced-facts)).                                                                                                                                                                                            |
| `reviewed_only`                                                | Only memory rows a person other than their writer attested at their current content ([reviewed rows only](#reviewed-rows-only)).                                                                                                                             |
| `since`, `until`                                               | Only rows dated inside the window: when what they state happened, else when they were written ([a date window](#a-date-window)).                                                                                                                             |
| `entity_type`                                                  | Only memory rows naming an entity of this accepted type or a subtype ([memories of one entity type](#memories-of-one-entity-type)).                                                                                                                          |
| `known_as_of`, `as_of`, `as_of_basis`, `stated_dates_only`     | Search what was recorded at another time, in this namespace alone, with `coverage` ([past-time reads](./past-time-reads.md#search-and-ask)).                                                                                                                 |
| `observation_date`                                             | `YYYY-MM-DD` anchor for relative dates in the query ("last week").                                                                                                                                                                                           |
| `top_k`                                                        | Window size, default 5, at most 500.                                                                                                                                                                                                                         |
| `bodies`, `body_budget_tokens`                                 | How much of each value rides the hit (`full`, `excerpt`, `none`, `unit`, `source`). Unset is `full`, the write-time clip, at every `top_k`.                                                                                                                  |
| `explain`                                                      | `true` carries each hit's `explanation` and `score_components`; unset and `false` carry neither, at every `top_k`.                                                                                                                                           |
| `short_summaries`                                              | A `kind:summary` row is served by its first 200 characters under `full` too ([kinds](#kinds)). Off by default.                                                                                                                                               |
| `render="reader"`                                              | Also return the hits as `memory.ask` reads them (`reader_block`).                                                                                                                                                                                            |
| `compact_repeats`                                              | When true, a block of 200 characters or more that matches an earlier step of the same run is replaced in `content_excerpt` by `[same as step N]`. Default false returns the stored text, and the hit order is unchanged. A `reader` render prints that text. |

A blank tag in `tags` or `exclude_tags` is dropped where the request is read, so it
filters nothing and counts as no filter. A hard tag filter (`tags` without `tags_soft`,
and `exclude_tags` always) holds on every result drawn from memory rows. Facts, the
current-state observation and a computed date difference come only from the rows it keeps.
A chunk of a row's value is tested by its key, among the rows the read reaches (its user,
session and run bounds): it is served when some live row of that key passes the required
tags and none carries an excluded tag, so another writer's row under the same key decides
for it too. Records, entity summaries and `derived_aggregate` carry no tags to check, so a
search with a hard tag filter serves none of them. A session digest repeats the texts of
its session's memories, is not checked for their tags, and is served as without the filter.
A `page` call reads the rows the first page's filter kept: one whose hard tag filter
(`tags` without `tags_soft`, with or without `tags_every`, and `exclude_tags`) keeps other
rows than the first page's answers 422, and one that sends none reads the page as parked.

`user_id`, `session_id` and `session_ids`, and the user and session a `read_scope` binds,
are conditions of these legs' statements: the fact leg, the chunk leg, records, session
digests, the current-state observation, a computed date difference and `derived_aggregate`
each pick only rows of that user, session or set of sessions, and with no user named
session digests, the observation and the date difference pick among the rows written for
no user. Under a `run_id` the observation picks among the rows written under that run, and
`derived_aggregate`, whose values store no run, counts a value only while the memory
behind it is a row of that run. An entity summary restates memories of every session and
an entity vector names a memory's key, and neither stores a session to test, so a search
bounded to a session or to a set of sessions serves no entity summary and adds no
entity-vector match to a row's entity boost. An entity vector stores no run either: a
search filtered to a run reads it, and its match counts only for a row the search serves
inside the run.

These reads beside the legs take the same conditions: the `recent_first` and
`anchor_first` rows, the rows a chunk takes its parent's entity overlap, dates and classes
from, the session digest a chunk takes its session's date from, the entities
`mention_boost` weighs, a hit's `include_usage` counters and the keys the key-match arm
tests before it reads. The `recent_first` and `anchor_first` rows are those of the session
the search is bounded to, inside the set of sessions when it names one too; a search
bounded to a set alone reads the rows of the set's sessions, and one bounded to neither
reads the rows written for no session. `*` as a search's `user_id` or `session_id` is a
name to its legs, not every user or session, and such a search reads no `recent_first` or
`anchor_first` row. The rows that give a chunk its parent's entity overlap, dates and
classes are the rows of the parent key inside the read's agent, user, session and run
bounds, under either memory authority. The digest that gives a chunk its session's date is
one written under the agent a private search names and under the read's user, so a digest
another agent or user wrote for a session of the same name dates none of the read's
chunks. A capture stores a session's digest under the request's `user_id` and the
[raw-turn chunks it keeps for a person](extraction.md#drawn-from-restricted-items) under
that person, so where the two differ a search bounded to the person dates such a chunk by
its parent. The entities `mention_boost` weighs are read from the rows inside the read's
user, session, set of sessions and run and, when the search names an agent, among that
agent's rows and the shared rows. A hit's `include_usage` counters are read from the rows
of the read's user, session, set of sessions and run and, when a private search names an
agent, from that agent's rows; the folded reinforcement they are compared with is kept per
agent and user, not per session or run. The key-match arm first tests whether any key can
match, over the rows of the agent it names with the shared rows and of the read's user,
session and set of sessions: a key only another agent, user or session holds starts no
read of the arm, and `retrieval_work.key_match_precheck_skipped`, the namespaces whose
read the test spared, says nothing of such a key. A recall credit lands on a row the
search could serve: the newest live row of a returned key inside the request's read scope,
the read's user, session, set of sessions and run and, when a private search names an
agent, among that agent's rows; a returned key that holds no such row takes none. A hit
whose leg names no row takes its body from a row of the read's session, from a row written
for no session in a read bounded to none, and from none under a set of sessions alone.
`retrieval_cost_estimate` counts the reads that run: no entity-vector query and no entity
embedding under a session bound, and no graph query or triple call for a search the graph
stages do not run for (one bounded to a user, a session, a set of sessions or a run, and a
private search of one agent's rows).

`entity_filter` accepts at most 64 names before deduplication. In each namespace searched,
a name expands to its cluster in that namespace's identity ([a name's cluster](../entity-graph.md#a-names-cluster))
and to the other spellings of it that the namespace holds (`repo` for `repos`, a stored `toma` for `Tomas`; see
[looking a name up](../entity-graph.md#looking-a-name-up)), the asked names first, at most 256 names. A larger
expansion is cut to 256 and the answer lists `identity_capped` in `degraded`. A row's entity boost is the share of
asked names it names, and an asked name counts once whichever of its cluster's names and spellings the row holds.
The answer's `identity` list names each asked name a namespace widened or hides, and a hit matched through another
name of the cluster carries it in `entity_via`.
Entity-summary seeds use the ordered distinct union of the asked names, query handles and query tokens found in the
summary vocabulary; the 257th distinct seed returns 422 `VECTOR_INPUT_TOO_LARGE`. Narrow the query or filter before
retrying. This refusal propagates through search retries, `memory.ask` and `loom_search`; these paths do not replace
the refused read with an empty or partial result.

A search that reads the whole namespace (scope `private`, no agent, `user_id`,
`session_id` or `session_ids`) over a namespace past `LOOM_SEARCH_SCOPE_CEILING_ROWS`
vector rows returns 422 `SCOPE_TOO_LARGE` with `field: read_scope` and `ceiling`;
`memory.search_trace` does the same. The answer carries the namespace's count in
`vector_rows` only when the caller's labels hide no row of the namespace. Narrow it by
agent, user or session, or with `read_scope` ([search cost
per tenant](../../architecture/failure-and-recovery.md#search-cost-per-tenant)).

`namespace_scope: "taken_up"` answers the addressed namespace as `this` does and adds a
second list, `taken_up_results`: up to three hits from the memory namespaces the caller
took up ([what a session is given from other namespaces](../namespaces-and-sharing.md#what-a-session-is-given-from-other-namespaces)
says what taking a namespace up is).

- **The home results do not move.** `results`, `abstain` and its code, `retrieval_risk`,
  `candidates_total`, the page handle and `next` are those of the same request with
  `this`. The taken-up hits are answered whether or not the home search abstains.
- **Its bounds.** The first three taken-up namespaces, in fan-out order, are each read
  once, for three rows, by the dense leg with the request's query vector and filters. A
  `context.pack` reads ten more of each, as it drops some of them.
  The reinforcement boost (`reinforcement_weight`) and the recency re-rank
  (`recency_pool_weight`) do not apply to its rows: a namespace's rows are ranked by
  similarity alone. No model is called and the query is not embedded again.
  `namespaces_searched` names the addressed namespace and then each taken-up namespace
  whose read completed; `namespaces_skipped` names the ones after the third, and those
  of the first three past the scope ceiling (below). A taken-up namespace past the
  fan-out cap (`LOOM_MEMORY_SEARCH_FANOUT_MAX_NAMESPACES`) is not read and not named.
  The three hits with the highest similarity are answered.
- **What drops a hit.** Its namespace's own verdict abstains; its similarity is below
  that namespace's abstain threshold; its current row is graded `high`, redacted,
  expired, no longer live, not an accepted row (a proposal, a rejected, superseded or
  duplicate row), or holds another body than the one the hit read; under the Postgres
  memory authority, the authority no longer serves it; or its content is that of a hit
  of `results` or of a taken-up hit with a higher similarity.
- **What a hit carries.** Its `namespace`, its excerpt and `author`: the recorded writer
  of its row, `""` when the row names none. `bodies`, `include_usage`, `explain`,
  `include_proposed`, `include_superseded` and `include_duplicates` do not apply to it.
  It earns no recall credit, and it is recorded in the served counters and the read
  receipts under its own namespace.
- **A read that fails or is slow.** The taken-up namespaces are read beside the home
  search, so the bound counts from the moment the home results are ready: from then on
  the taken-up part as a whole adds at most 300 ms. On a host with no free core for
  those reads, the home search itself is slower while they run. The one bound covers the
  read of which namespaces were taken up, the namespaces' reads and the read of the
  current rows of the hits. A namespace whose read fails, or has not answered when its
  share of the bound ends, is left out of that answer, and `degraded` names it:
  `memory.search: taken_up_namespace_dropped (<namespace>)`. A page of the hits a reply
  budget cut from that answer repeats the note only to a reader who still reads the
  namespace. When the read of which namespaces were taken up fails or has not answered
  by then (`taken_up_unread`), or the read of the current rows of the hits fails or does
  not answer inside what is left of the bound (`taken_up_rows_unread`), no taken-up hit
  is answered. The search itself
  answers in each case.
- **What a read costs.** A namespace's read scans that namespace's vectors, and a
  [codes-first read](../../architecture/clickhouse.md#vector-storage) rescores its
  candidates on their full vectors. Its cost therefore grows with the namespace's rows
  and with the embedding dimension, and a namespace that does not answer in time on
  the deployment's ClickHouse is left out as above. A namespace's read that is cut
  stops on ClickHouse within a second of the cut: it is sent
  [read-only](../../architecture/clickhouse.md#statement-classes-deadlines-and-traffic-classes),
  so ClickHouse stops it when the server closes its connection, and it does not scan
  on to the read deadline (`LOOM_CH_TIMEOUT_READ_S`).
- **Past the scope ceiling.** A taken-up namespace that holds more vector rows than
  the scope ceiling (`LOOM_SEARCH_SCOPE_CEILING_ROWS`) is not read by a search that
  would read it whole: that read would be cut at every search. A search narrowed by an
  agent under scope `private`, by `user_id`, `session_id` or `session_ids` reads it, as
  it is served when it addresses the namespace by name. `namespaces_skipped` names a
  namespace left unread, and `degraded` does not, since no read failed. The count is the one the ceiling keeps for a search of that
  namespace itself, counted beside a search and kept for
  `LOOM_NAMESPACE_SCAN_SIZE_TTL_S`, so a namespace with no count yet is read.
- **Under a full pool.** The taken-up reads take slots of the server's ClickHouse pool
  (`LOOM_CH_POOL_MAXSIZE`) beside the home search's statements, and start only when
  the pool has room: the read of which namespaces were taken up when two slots are
  free and no statement waits for one, the namespaces' reads when two slots a
  namespace are. Otherwise they are not sent, so they take no place in the pool's
  queue ahead of a home statement, and `degraded` names what was left unread
  (`taken_up_unread`, or `taken_up_namespace_dropped` for each namespace). A read that
  started holds its slots until it answers or is cut.
- **Who gets none.** A token bounded to one user or session, a request whose
  `read_scope` is below `namespace`, a request whose `scope` is `shared`, and a request
  for a parked `page`. A request that sends a time field with the value is refused with
  422 `PAST_TIME_UNSUPPORTED`, as with `all_mine`.
- **Under an `all_mine` default.** Where the deployment's default scope is `all_mine`
  the value reads as `all_mine`: the hits of every namespace the caller reads are in
  `results`, and `taken_up_results` is empty.

`memory.search` and `context.pack` take the value; a pack prints the hits in its
`taken_up_memories` section ([`context.pack`](../unified-search.md#contextpack)).
`memory.ask`, `memory.search_trace`, `search.query` and the other operations with a
`namespace_scope` answer 422 to it.

`private_results` holds up to three of the caller's own
[private notes](../namespaces-and-sharing.md#private-notes) about the addressed namespace,
whatever the `namespace_scope`. Each carries `private: true`, `private_to`, the caller's own
`namespace` and its `author`.

- **Only their owner is answered them.** Anybody else's answer is the one it would be with
  no note written, and has no such field. Neither has the answer to a caller who has none,
  to a later `page`, or to a search at another time.
- **The namespace's results do not move.** `results`, their counts, their verdict and
  `coverage` are those of the same search without the notes. A note that `all_mine` found
  is in `results` with the same two fields and is not listed twice.
- **Its bounds.** The notes are read as a taken-up namespace is: beside the search, by
  similarity alone, over the threshold of the caller's own namespace, adding at most 300 ms.
  A read that fails or is slow answers none, and `degraded` says
  `memory.search: private_notes_unread`. The filters of the request hold but `agent`: a note
  is the person's, whichever agent saved it. A reply over its
  [budget](../../reference/read-envelope.md#reply-budget) leaves the notes out before any of
  `results`, with the same word in `degraded`.
- **Where it is recorded.** The served counters and the read receipts of a note are those of
  the caller's own namespace.

#### Reviewed rows only

`reviewed_only: true` keeps a memory row only when a person other than its writer
attested it at its current content: `verified_by` names a person (`human:`), differs
from the row's writer, and the attested hash is the row's stored content hash. A
service account's attestation, a writer's own and one made before an edit do not count,
and a row with no stored content hash does not pass. The row must also be live and of a
status a default search serves, whatever `include_duplicates`, `include_superseded` and
`include_proposed` say. A hit's `verified` is true for any live attestation (false on a
hit served its source passage, whose text no attestation binds), so it does not tell
these rows apart; the filter does. One writer's own attestation counts: a decision the
extractor mined from a document whose current content is a reviewer's correction
(`decision.review action=correct`), which made them its writer, passes while nobody else
confirmed it, since the review records hold that person's `correct` record with that
content as its result. A decision a person recorded passes only once another person
confirms it, whatever agent it was recorded under: the exception needs the decision's
first version in its history to be the extractor's, so one whose first version the
memory retention window removed does not pass. The check reads those records and that
history once per filtered pass, for the decisions that fail only on that rule, and drops
them when the read fails.

The filter runs on the ranked pool before the page is cut, so the page fills with
reviewed rows from below the unfiltered cut, and the pool is widened by
`LOOM_MEMORY_SEARCH_QUALITY_POOL_MULTIPLIER` (once, with or without `quality_filter`).
Hits that are not memory rows are not served: chunks, records, session digests, entity
summaries, observations, computed rows, `derived_aggregate` and promoted shared rows.
Chunks and records hold no place in the pool either: no record is read, and a chunk
leaves each namespace's pool before it is cut, after the chunks of a long row's own
value are folded onto that row. A
governed definition is served when its namespace-wide source row passes the rule.
The rule holds for the other definitions a hit's `use_guidance.definition_dispute`
lists: one whose current text no person other than its writer attested is listed with
`body: null`, the object reads `incomplete`, and a text built from the object prints
`(text not shown)` for it. A later page of a filtered search applies the same rule.
`taken_up_results` holds reviewed rows only. `retrieval_work.review_filter_dropped`
counts the rows the filter dropped. The filter fails closed: when the read of the
rows' current state fails, the search serves none of them and `degraded` names
`review_check_rows_dropped`. A search that finds nothing under the filter records no
[knowledge gap](../../architecture/knowledge-gaps.md): rows nobody reviewed may answer
the query.

A request that combines the field with `as_of`, `known_as_of`, `recent_first`,
`anchor_first`, `bodies` `unit` or `source`, or `legs` without `memory` answers 422
`VALIDATION_FAILED`, naming the field. A `bodies` value the namespace's
`retrieval_defaults` set counts as the request's: where the default is `unit` or
`source`, the message says the value is the namespace's default, and the caller sends
`bodies: "full"` (or `excerpt` or `none`) with the field. A server that does not know
`reviewed_only` answers unfiltered hits and names it in `ignored_args`: a caller that
depends on the filter checks that list. `loom memory-search --reviewed-only` sends
`bodies: "full"` with the field, checks that list, prints no hit and exits 1 when the
field is in it.

`search.query` and `context.pack` take the field too: each runs this search with it and
names the sections it did not search or left out
([`loom_search`](../unified-search.md#reviewed-rows-only),
[`context.pack`](../unified-search.md#a-pack-of-reviewed-rows-only)).

#### A date window

`since` and `until` keep a memory row only when its date is inside them, both ends
included. A row's date is its `valid_at`, when what it states happened, or its write
time when it has none. A decision mined from a meeting or a chat has the time its
outcome was said as its `valid_at`, so a decision mined today from last week's meeting
is dated last week. Each bound is an ISO 8601 time with an offset
(`2026-11-02T00:00:00Z`) and compares to the second; either may be sent alone, and
`until` earlier than `since` answers 422 `DATE_RANGE_EMPTY`.

The legs that read the rows' search copies skip the rows a copy dates outside the
window, and every row the legs found is checked against its stored dates before the page
is cut, with one read of each row's `valid_at` and `created_at`. A copy is written again
when its row is revised or re-embedded, so for a row with no `valid_at` only that read
holds the date the row was first written. Hits that are not memory rows have no such
date and are not served while a window is set: chunks, records, session digests, entity
summaries, observations, computed rows, `derived_aggregate` and promoted shared rows; no
governed definition is placed first either. `retrieval_work.date_window_dropped` counts
the hits the window dropped. The check fails closed: when the read of the rows' dates
fails, the search serves none of them and `degraded` names `date_window_rows_dropped`.
The window applies with `reviewed_only` too, and to `taken_up_results`. A search that
finds nothing inside a window records no
[knowledge gap](../../architecture/knowledge-gaps.md).

A request that combines a window with `recent_first`, `anchor_first` or
`scope: "shared"` answers 422 `VALIDATION_FAILED`, naming the field: the tiers place
rows read outside the ranked pool, after the check, and the shared scope reads only
promoted shared rows. A window dates today's rows, so a request that combines it with
`as_of` or `known_as_of` answers 422 `PAST_TIME_UNSUPPORTED`. Every page of a windowed
search serves the rows its first call kept; a page call that sends another `since` or
`until` answers 422. A server that does not know the fields answers unfiltered hits and
names them in `ignored_args`: the Python and TypeScript SDKs raise `NotAppliedError` on
such an answer, and `loom memory-search --since <time> --until <time>` prints no hit and
exits 1. `search.query` passes both to its memory and knowledge legs
([`loom_search`](../unified-search.md#a-date-window)).

#### Memories of one entity type

`entity_type` keeps a memory row only when one of the entities it names (its
`entities`, not an entity named only as a relation end) is of that accepted type or
of a subtype at any depth, as the [entity-type filters](../entity-graph.md#entity-type-filters)
of the facts reads do. It takes a type's name or an alias. Each namespace the search
reads resolves the type in its own vocabulary: one where it names no accepted type is
not searched and `type_check.skipped` names it, and the request answers 422
`entity_type_unknown` or `entity_type_pending` only when the type resolves in none of
them. `loom memory-search --entity-type` prints either refusal as the server words it,
the accepted types included, with each way out it names as a `loom ontology` command:
`loom ontology list --kind entity_type` lists the namespace's entity types,
`loom ontology set NAME --kind entity_type --apply` adds one, and
`loom ontology accept <type> --kind entity_type --apply` accepts the pending one.

The legs read only the rows naming an entity the type rows give the type, under the
request's agent, user and session. The namespaces the search reads share one read of the
type rows, made while the query is embedded; the taken-up namespaces and the caller's
home are each read beside it, the home across the caller's agents as its notes are.
Where the type covers more than 10,000 entities, or that read passes its row cap, the
legs read every row and the check below decides alone: `type_check.ranked_only` names
the namespace, and fewer hits may show. Every hit is then checked on the ranked pool
before the page is cut: the entities of each row are labelled by the type rows' vote,
and a row with no entity of the type is dropped and counted in
`retrieval_work.entity_type_dropped`. Hits that are not memory rows are not served:
chunks, records, session digests, entity summaries, observations, computed rows,
governed definitions and promoted shared rows. A search under the filter records no
[knowledge gap](../../architecture/knowledge-gaps.md).

The check fails closed. When the vote of a namespace passes its row cap, that
namespace's hits are left out, `type_check.partial` is true and `degraded` names
`entity_types_capped`; a vocabulary or type read that fails answers 503
(`ontology_unread`, `entity_types_unread`). The match is on the names a row stores, so
an entity typed only under another name of its identity cluster is missed here and found
by a facts read that names it.

`type_check` is in the answer only with the field: `{ranked_only, skipped, partial}`,
and `explain=true` says the same in `score_explanation`. `taken_up_results` and
`private_results` hold rows of the type only, each namespace resolving the type for
itself, and `type_check` names those of them not searched or checked on their ranked
hits alone; the caller's home is named only to its owner, as their private notes are. A
request that combines the field with `scope: "shared"` answers 422 `entity_type_scope`
(a shared row carries no type rows), and one with `recent_first`, `anchor_first`,
`as_of` or `known_as_of` answers 422 naming the field. Every page of a typed search
serves the rows its first call kept, with the `type_check` of the search's own pass, not
of the taken-up or private-note reads beside it, less any namespace the caller no longer
reads; a page call that sends another `entity_type` answers 422. A server that does not
know the field answers hits of every type and names it in `ignored_args`: the Python and
TypeScript SDKs raise `NotAppliedError`, and `loom memory-search --entity-type <type>`
prints no hit and exits with status 1. `search.query` takes the field too and answers
its memory section alone
([`loom_search`](../unified-search.md#memories-of-one-entity-type)).

#### Memories kept for one session, branch or person

A memory tagged `scope:session`, `scope:branch` (with its `branch:<b>` and
`repo:<10 hex>` tags) or `scope:person` (with its `person:` tag) applies to one line of
work. `memory.search`, `memory.get` and `memory.list` serve it on any line, with
`fact_scope` (`session`, `branch` or `person`), `fact_branch` on a branch memory, and
`fact_scope_label`, the label a line prints: `(this session only)` on the request's own
session line, `(applies to: session of 12 Dec)` for another session's, `(branch feat/x
only)`, `(applies to you)` or `(applies to dana)`, its writer when the writer is the
person it applies to (`(applies to one person)` when a teammate revised it last, or a
search could not read the writer). An undecided memory's line names both,
`(undecided, this session only)`. `memory.list` takes `applies` (`session`, `branch` or
`person`) to list one scope's memories.

`fact_branch` is the first `branch:` tag, as stored, that is a branch name in the form a
line names one: up to 200 lowercase letters, digits and `._/+-`. A memory saved with
`only_for: "branch"` always stores that form. A tag in any other form, such as
`branch:Feature/Retry` written without `only_for`, matches no line's branch, so when no
tag is in that form `fact_branch` is left out and the label reads
`(applies to one branch)`.

A session memory ends once its session lineage has had no run open for
`LOOM_MEMORY_SESSION_SCOPE_IDLE_SECONDS` (a day by default); a run opened again in the
lineage reopens it. For a request narrowed to one user or session the runs that count are
the ones inside its
[read scope](../../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace):
that user's runs in the lineage, and under `own_session` that user's runs in that
session; a session memory whose lineage has no run inside the scope has not ended. A
branch memory ends when a pull request from its branch merges at or
after it was written, as the code namespace's pull request history records it; a pull
request from a fork ends nothing. An ended memory
keeps its content and history. The automatic surfaces stop serving a branch memory on
its branch once the branch merged. `memory.search`, `memory.list` and `loom_search`
with `include_scoped` mark it with `fact_scope_ended`, and a search hit, in `reader_block`
too, reads `(session ended)` or `(branch feat/x merged)`, or `(branch merged)` when it
has no `fact_branch`; another session's memory that has not ended reads
`(applies to: session of 12 Dec, "fix flaky test")`, with the goal of that session's
newest run inside the request's read scope when the run is on the record.
`memory.list` takes `applies: "ended"` to list the ended ones, and the coding plugins
say once a week at session start how many of your session and branch notes ended. A
branch whose repository you cannot read reads as never merged.

The automatic surfaces (the startup primer and `context.pack`, `memory.for_file`, the
memory stack, the procedures a pack or the stack matches, and `loom_search`) serve a
scoped memory only on its line: the session
lineage the request names with `X-Loom-Lineage`, the branch it names with
`X-Loom-Branch` and `X-Loom-Repo`, and its session owner
([headers](../../reference/http-api.md#headers)). A request that names no line is served
no session or branch memory. `loom_search` serves every scoped memory, labelled, when the
call sets `include_scoped: true`, as an agent does to review the notes kept for its task.

Of these surfaces, all but `loom_search` also leave out two kinds of memory, in every mode:

- one nobody decided (`stage=undecided`, see
  [stage and speaker](extraction.md#stage-and-speaker)), until a person decides it, as a
  pin does; a pack also leaves out the copy `memory.promote` made of one, while the memory
  holds the copied text;
- one tagged only with repositories the request does not name: a memory with no `repo:`
  tag, or with one of the request's, is served. `context.pack` and `memory.stack` take
  the request's repositories from `X-Loom-Repo-Ids`, which lists every repository the
  checkout answers to, a fork and its upstream for example; `memory.for_file` takes them
  from the `repo:` tags of its `tags`. A request that names none is served every
  repository's memories, except that `memory.for_file` then reads only the untagged ones
  of a namespace the caller took up.

Such a memory leaves before the limit, so the next one takes its place; a pack with a query
drops the undecided ones at the end of its search, which looks for a few more hits and does
not count them for its confidence. A chunk of a session's raw turns is judged by its
memory's repository alone, so the turns an undecided or scoped memory came from can still be
printed. A count or a sum a pack prints rests only on memories it would serve, so on none
kept for another session, branch or person either. A session digest that repeats a memory
the pack leaves out is not printed. A pack prints no date difference, no current-state
observation and no entity summary. `memory.search`, `memory.list` and `loom_search` still
serve both kinds, the undecided one labelled. The two searches rank both, and a memory off
the request's line, a few places below the others
([what is settled here ranks first](../../concepts/retrieval-and-ranking.md#what-is-settled-here-ranks-first)).

`memory.apply_everywhere` makes a scoped memory apply everywhere, as a new version
without its scope tags; the provenance tags (`lineage:`, `branch:`, `repo:`) stay, and
`undo: true` restores the scope the last one removed. `loom memory apply-everywhere
<key or phrase> --namespace <ns>` and the dashboard's memory panel (**More actions**, **Apply
everywhere**) call it ([scoped memories](../../architecture/memory-architecture.md#scoped-memories)).

#### Replaced facts

A search serves what holds now. To read what held before, or why it changed, send
`include_superseded: true` to `memory.search`, `memory.ask`, `memory.list` or
[`loom_search`](../unified-search.md#replaced-facts): a fact that a later write replaced
under another key is served too, with `status: superseded`. A hit of `loom_search`,
`memory.search` or `memory.ask` sent with no time field also names the key that replaced
it in `superseded_by` and when in `superseded_at`; an entry of `memory.list` carries the
status alone. In a search or an ask with a time field no hit names a successor, and
`superseded_at` is when the key's next version was committed.

With no time field, `memory.search` and `loom_search` also follow the stored link from the
facts they found to the ones those replaced, one step back and for at most half of `top_k`:
"what did we use before chDB?" returns the engine that chDB replaced
([how they rank](../unified-search.md#replaced-facts)). One that moves up has a
`rank_score` just below that of the fact that replaced it, and under `explain: true`
`score_components.replaced_lift` is how far that is above its own. One under a
`min_similarity` that the request or the namespace's `retrieval_defaults` set does not move
up. `retrieval_confidence` compares the first hit with the next one that did not move up.
`memory.ask` serves the replaced facts its own search finds.

Without `include_superseded`, a retired name still leads to what holds now. When the query
uses a specific name (a flag, a variable, a path, a command, a tool or a product) that no
memory found mentions, `memory.search` and `loom_search` look for replaced facts that do and
serve the live fact at the end of each one's chain, up to four links on. Such a hit names the
replaced key in `matched_via_superseded`, and its `similarity` is at least that of the
replaced text. The replaced fact itself is not served. At most three facts join a page this
way, in its free places or else its last ones, up to half of `top_k`; a memory the query
names itself keeps its place. Both facts must pass the caller's read scope, label checks,
date window and `reviewed_only` requirement. The result filters `exclude_keys` and
`min_body_chars` apply to the live fact. A later page checks the replaced fact again.
A caller who may no longer read it gets the live fact without
`matched_via_superseded` and without the similarity the replaced text gave it.
`recipe: "fast"` leaves the step out, and `loom_search` does not take it for the decisions
it adds from the scoped repository's namespace.

A value its writer rewrote under the same key leaves no such row:
[`memory.history`](./history-and-provenance.md#versions-memoryhistory) lists each version
of the key. For what held on a day, send `as_of`, with `include_superseded: true` when the
fact may have been replaced since; `known_as_of` answers what Loom served then
([past-time reads](./past-time-reads.md#search-and-ask)).

### Query snippets

Set `snippet_chars` to 40–4,000 on `memory.search` to focus each `content_excerpt` on the
query. For example, `{"query": "src/net.py retry_delay", "snippet_chars": 320}` asks
for the lines with the most distinct query terms. Each `…` at a cut counts toward the
limit. A short excerpt stays whole and a hit with no matching words keeps the prefix
within the limit. Decisions and constraints keep their stored excerpts, even if they
exceed the requested length. When fitting snippets to the memories section, a context pack
omits a decision or constraint that exceeds its share. Earlier sections can still
leave the final pack too little space to show the whole memories section.

Loom selects snippets after ranking, without a model call. For a clipped fact it can
read past the first 1,200 characters when the stored revision still matches. The search
examines up to 128,000 characters of whole values across the hits and uses the stored
excerpts for the rest. Private notes and hits from taken-up namespaces use their
returned excerpts so those reads stay within their deadlines.
A snippet can show a late match in a retrieved note. It does
not add words to the search index. Omit the field to keep the usual prefix.
With `bodies: "excerpt"`, the configured excerpt limit still applies.
With `short_summaries`, a summary cut to a snippet keeps `body_truncated: true` and
the `memory.get` call in `next` that reads the whole summary.
`bodies: "none"`, `"unit"` and `"source"` keep their own behavior.

### Kinds

A row's kind is the name in its `kind:<name>` tag (`kind:false_positive`,
`kind:maintainer_preference`, `kind:summary`). `memory_type` names the plane a row is
retrieved on, so rows of one type differ by kind only in their tags. Two fields read it,
from the tags the search legs already read with each hit:

- `kinds_first`: on the first page, the served rows of the named kinds come ahead of the
  others, each group in rank order. A pull-request review that passes
  `["false_positive", "maintainer_preference"]` reads its lessons before the summaries
  that outrank them. It orders the rows and picks none: the window, the similarity floor,
  the abstain and confidence gates and the changed-code move are those of the same search
  without it, so a lesson ranked past `top_k` stays on a later page, which serves its
  rows in rank order. Rows placed by something other than their rank (computed evidence
  and observations, governed definitions, tier and identifier-match rows), rows under the
  similarity floor or the abstain threshold, and rows the changed-code move applies to
  (served lower, or left in place for a question about which came first) stay where the
  search put them. Under `bodies` `unit` and `source`, `memory.search` spends the body
  budget on the rows in the order they are served; `search.query` spends it in rank order.
  It orders `results` only: a `reader_block` (`render="reader"`) reads its rows in
  `memory.ask`'s evidence order, rank order or by date for a question about time, and
  `loom_search`'s memory section reads the leading home fact first, then rank order (all
  by date for a question about time). A `tags` filter serves only the named kinds instead.
- `short_summaries`: a `kind:summary` row, the summary of something longer such as a pull
  request, is served by its first `LOOM_MEMORY_SEARCH_EXCERPT_CHARS` (200) characters when
  it is longer, under `bodies` `full` and `excerpt`, with `body_truncated: true` and its
  `memory.get` in `next`. The call names the row's `namespace`, `memory_key` and `agent`,
  and its `user_id` and `session_id` where they are not `-`, so it reads that row: one key
  holds a row per writer and session, and a client that follows the call fills a missing
  namespace with its own default. A shared row carries no tags, so only `bodies` `unit` or
  `source` serves one short (below). Each value in a call is a JSON string, with `<`, `>`,
  U+0085, U+2028 and U+2029 written as `\uXXXX`, so the text around the call (a block that
  escapes `<`, a line that ends at a line separator) leaves it whole. Every MCP toolset and
  profile lists `agent`, `user_id` and `session_id` on `loom_memory_get`, each with its
  description, so a model passes what the call names. Every other row keeps `bodies`, a
  decision or constraint is served as stored, and `unit` and `source` serve whole values as
  asked. The stored row is not changed. `loom_search` and `context.pack` (the coding
  plugins' per-prompt recall) turn it on; `memory.search` and `memory.ask` leave it off, so
  a reader that answers from whole bodies keeps them.
- A row served short, a summary served by its head or a `bodies` `unit` or `source` value
  over the body budget or whose body no read returned, ends with
  `[cut here: <its next> reads the whole record]` in its paragraph of `reader_block`
  (`render="reader"`), its excerpt cut so the two fit the block's 2,000 characters a row,
  and in its `loom_search` line.
- A definition whose `use_guidance.definition_dispute` lists other definitions of its
  name is followed in `reader_block` by one indented item for each,
  `- [<other key> by=<writer>] <lead> <text>`, inside the definition's paragraph: data
  with its own writer, under a lead that prefers no definition. When a disputed
  definition's object reads `incomplete`, the last printed of the definitions that share
  a key with it ends with
  `(disputed: the definitions of this name may not all be shown in full)`
  ([reading the memory section](../unified-search.md#reading-the-memory-section)).
- A shared row's copy is in `loom.shared`, and under the Postgres authority in its shared
  head. `memory.get` does not read the copy: it reads `loom.memory`, where the key names
  other rows. `unit` reads the copy itself, and a governed definition carries its whole
  value already. Over the budget, a shared row's `next` is the same search with a larger
  `body_budget_tokens`, `memory.search` or `search.query`, when that search at the largest
  budget serves it whole: 32,000 tokens, or, where that is lower, the reply budget past
  8,000 characters kept for the rest of the reply, in tokens (its characters / 4), each body
  then costed as the reply writes it, its JSON with non-ASCII characters escaped, since a
  body the reply cannot hold is cut again by the transport. The bound is an estimate: a
  reply whose other content takes more than that still has the body cut.
  `memory.ask` returns its search's hits in `results` with that `next`; there the
  call to repeat is the ask, with a larger `body_budget_tokens`. A shared row whose copy no
  read returned, such as one demoted since, whose copy reads as high (a credential, card
  number, SSN or stated PIN), or that the same search at the largest budget does not serve
  whole, keeps its clip and has an empty `next`. A copy is judged by its own row, not by its
  source row. It stays promoted until an admin demotes it or an erasure of its source's user
  or namespace tombstones it, and `loom.shared` holds no sensitivity label: a label the
  source row is given later does not reach the copy, and a copy whose source row is deleted
  with `memory.delete` after the promotion is still served. A copy that reads as high still
  takes its room in the budget.
- A record (`source: "record"`, a row of `loom.memory_records`, which `memory.get` does not
  read) is keyed by its parent fact or `record:<schema>:<id>`; a read of the parent's key in
  `loom.memory` returns the fact, not the record. The records leg serves an active record
  while its `valid_to` has not passed, as `memory.record.query` does; a requirement,
  hypothesis, experiment or decision record whatever its end
  ([typed records](writing.md#typed-records)). It serves none to a reader its writer's
  memory row at the key is not served to, whatever label the record carries
  ([labels](../../architecture/labels.md#every-rewrite-carries-them)). Under `unit` a record
  keeps the text the records leg renders from its own row, the text `full` serves: up to 12
  of its fields, with no length clip. It is not marked `body_truncated`.
- Under `source`, a fact is served the turn of its oldest live link whose evidence row the
  read's scope admits, with that link's span. `loom.memory_belief_sources` keeps one row
  per namespace, key and turn, with no memory id in its key, so a later link of another
  memory with the same key replaces a memory's link to that turn, and a later live link
  ends a tombstone. A link is read by its latest row, the one a merge keeps, and dated by
  it. A turn two memories of one key link in different seconds is the passage of the
  memory of the later link alone, and a link written again in a later second than its
  tombstone is open, merged or not. `created_at` is whole seconds and a tombstone wins a
  tie, so a link written again in its tombstone's second is closed until a merge keeps the
  row written last; of two live links of one second the read takes the first it meets until
  a merge keeps the one written last.
- Under `source`, a shared row other than a governed definition, and a record, are
  served the passage linked to their key, as a fact is; a governed definition keeps its
  whole value. A shared row's `next` there is the one the `unit` step named, which
  weighs the copies a larger budget would serve and not the passages, so a row whose
  passage only a larger budget would serve can have an empty `next`.
- A row served short with an empty `next` ends with `[cut here]` alone.

### Ranking terms beyond relevance

Each has a request field and a deployment default. `personalization="none"` turns every
user-derived term off for one request, and `semantic` mode, the default, has none of them.

| Term          | Control                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Reinforcement | Use lifts a row, decaying with a half-life (`LOOM_MEMORY_SEARCH_REINFORCEMENT_WEIGHT` 0.15, `…_HALF_LIFE_DAYS` 90). Use comes from `run.complete(memories_used=…)`, `memory.outcome_run`, `memory.outcome` and the keys `memory.ask` cites; the `usage_fold` worker folds it. A `harm` event takes back earned boost but never ranks a row below its relevance. Being shown adds nothing. A pinned row takes no boost, and a locked or verified one does not decay.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| Confidence    | `confidence_weight` (default 0.1) × the row's `confidence`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Metadata      | Soft tags and categories, `demote_tags`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Key match     | Rows whose key covers the question's content words, as a tie-break (`LOOM_MEMORY_SEARCH_KEY_MATCH_MODE`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Provenance    | `LOOM_MEMORY_SEARCH_TRUST_WEIGHT` (default 0, off): a bounded term for source class and attestation.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| Recency       | `recency_pool_weight` re-ranks a "latest" / "most recent" query by date.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Reranker      | `rerank`, or the namespace's `rerank_endpoint`: `builtin:cohere[:model]`, `builtin:openai[:model]`, `builtin:local[:alias]` (a cross-encoder on the server's CPU, no key) or the name of an endpoint in `LOOM_RERANK_ENDPOINTS_JSON` (a URL is a 422). It orders the fact pool the results are cut from, `builtin:local` its first 30, or fewer when its time is short, named `partly_reranked` in `degraded` ([a short head](../../operations/deployment.md#providers)), with the rest after them in fused order (the abstain and confidence gates still read the fused order, and the similarity floor still puts rows under it last or drops them); an endpoint of Loom's own shape names rows by key, so the rows of a key it names twice keep their fused order ([rerank endpoints](../knowledge.md#searching)). Past the endpoint's own `timeout_s` (`LOOM_RERANK_ENDPOINT_OPTIONS_JSON`), else `LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S` (8 s), for the provider call, connect included, it keeps the input order and says so in `degraded`; it never drops a candidate. |

### Query spelling

An embedder reads `datalakecatalog` and `DataLakeCatalog` as different strings. So a query
of at most `LOOM_MEMORY_SEARCH_QUERY_SPELLING_MAX_WORDS` words (default 6) embeds each
all-lowercase word of four or more letters in the identifier spelling the caller's rows in
the addressed namespace use: one with a capital past the first letter (`DataLakeCatalog`,
`PREWHERE`), used by at least two rows and by twice as many as write the word plainly. A
sentence-initial capital is not evidence of how the corpus spells a word, so title case
counts as plain and `what` never becomes `What`. Lexical matching is case-insensitive
already and is unchanged.

A caller that may read the whole namespace takes the counts from a roll-up of the
namespace's served rows (`loom.memory_spelling_freq`), refreshed once a minute, in one read
by key: a new row counts from the next refresh, the counts are within a few percent, and the
body's filters do not change them. The roll-up holds the rows an unfiltered search reads:
served statuses only and no `reflection` rows (`episodic` and `profile` rows have no search
row at all). A search that names `memory_type="reflection"` or widens the statuses
(`include_proposed`, `include_superseded`, `include_duplicates`) takes the same counts, so a
spelling only those rows write does not respell its query. A narrowed caller (`own_user`,
`own_session`, or a token bound below the namespace) counts its own rows instead, so no
spelling only other users write reaches its query.

The lookup runs beside the embed of the query as typed, and its answer is cached for a
minute. A rewrite shows in `retrieval_work.query_spellings` (`memory.search_trace`:
`query_spellings`). The first time, it costs a second embed, of the respelled text; while
cached, only the respelled text is embedded, and the text as typed only if that embed fails.
After a timeout the try as typed gets 0.25 s, time for an embedding-cache hit, so a hung
provider still answers `EMBED_TIMEOUT` within one embed bound plus 0.25 s. A search fails
only when every embed it tried failed, so a provider that refuses fails it once the lookup
has answered (at most 0.4 s). The query embeds as typed, with
`retrieval_work.query_spellings_skipped` set (`memory.search_trace`:
`query_spellings_skipped`), when the lookup fails or runs past 0.4 s, when the namespace is
backing off after three such failures of narrowed lookups in a row (a minute, doubling with
each further failure up to an hour; a success ends the streak), or when the respelled embed
fails. A whole-namespace lookup never backs off. `retrieval_cost_estimate` is made before
the lookup answers, so it counts one embed even when a rewrite adds a second.
`loom.search_trace_log` keeps the query as typed, so a logged query can score differently
from a fresh embed of the same text.

### Similarity floor and abstain

With `LOOM_ADAPTIVE_THRESHOLDS` on (the default), a boot probe derives the search gates
from the live embedder's score distribution; `calibration.get` shows a namespace's
calibration. The scalar settings (`LOOM_MEMORY_SEARCH_MIN_SIMILARITY` 0.22,
`LOOM_MEMORY_SEARCH_ABSTAIN_THRESHOLD` 0.30) apply when adaptivity is off or the embedder
is fake; then re-bench after an embedder change.

A namespace (`retrieval_defaults`) or request may set `min_similarity` and `floor_mode`:
`readmit` keeps sub-floor hits labelled `below_threshold`, `ids_only` returns them
without bodies, `drop` removes them. Under `drop` with no `min_similarity` set, a
[replaced fact](#replaced-facts) stays when the fact that replaced it clears the floor.

When the best hit is not good enough, the response says `abstain=true`:

| `abstain_code`              | Meaning                                              |
| --------------------------- | ---------------------------------------------------- |
| `no_match`                  | Nothing in scope matched.                            |
| `below_threshold`           | The best hit is under the similarity floor.          |
| `low_calibrated_confidence` | The calibrated confidence of the top hit is too low. |
| `entity_absent`             | The entity the question is about is not in memory.   |
| `page_expired`              | A `page=` handle named a parked list that is gone.   |

`retrieval_risk` grades the answer `low`, `medium`, `high` or `abstain`. Treat an abstain
as "Loom does not know". Branch on `abstain_code`, never on the free-text
`abstain_reason`. If `pending_extraction > 0`, a deferred `memory.set_from_messages` for
this scope has not run yet, so a thin result is not evidence of absence.

`calibration_explanation` names what `retrieval_confidence` weighs. Its `evidence_support`
counts the live links from the memories the hits name to their source turns, and no link
of another row of the same key that the caller is not served. A record hit names the
memory it cites. A shared hit names the row its copy was promoted from and counts the
memory of that row's newest version, only where the search reads it and while that version
in the namespace is live: a restored memory's own links, and after the key is set again
the new memory's alone. A copy that names no memory counts nothing. A conversation chunk
and an observation count nothing either: no link is stored under their keys.

### Where an empty answer looked

An answer that found nothing says where it looked, in one sentence in `searched`:
"Nothing found. Searched: payments and your private notes, nothing else."

- **Which answers have it.** A `memory.search` with no hit in any of its lists, a
  `memory.get` that answers `found: false`, and a `loom_search` with no hit in any section.
  Over MCP the text of each starts with it, and a search that abstains has it too,
  beside the nearest memories. An answer that found something, a later `page` and a
  `loom_search` that ran neither its memory nor its knowledge section have none.
- **What it names.** The addressed namespace, unless `namespaces` leaves it out, then the
  others the read was over: those `namespace_scope` or `namespaces` added, and in
  `loom_search` those of the memory and knowledge sections. An `all_mine` search that ended
  on a close match before it reached a namespace does not name it: search that one by name.
  It names five and counts the others.
- **Your private notes** are named to every person whose
  [private notes](../namespaces-and-sharing.md#private-notes) the read looks for, whether
  or not they have written one. A service account, a token that does not reach the person's
  own namespace and a read at another time do not name them.
- **What was cut.** A namespace or the private notes that failed or were not read in time
  are in a second sentence instead: "Not searched in time: deploy." So is a taken-up
  namespace whose matches were dropped because their rows were not read. In `loom_search` a
  namespace that one of the two sections searched is in the first sentence, and
  `coverage` names the section that failed.
- **What it leaves out.** Memories the caller may not read are never counted or mentioned.
  The sentence is the same whether or not one matched in another person's private notes or
  in a namespace the caller does not reach. For the same reason a repository is named as
  searched when the permission checks of its connected documents ran out of time.

### Paging

`candidates_total` is the size of the fused pool, counted in rows. One key holds a row
per writer and session, so a search can serve several rows of one key, each with its own
`session_id` and text. `LOOM_MEMORY_SEARCH_PER_KEY_CAP` bounds how many, except for
aggregational and `temporal_diff` queries; 0 means no bound. Of a key with more ranked
rows than the bound, the best-ranked keep their places; under a bound of 1 that is the
best-ranked row alone. Above 1, the newest of the rows the search ranked (the latest
`valid_at`, else the event date, else `created_at`) takes the last of those places when
rank alone leaves it out. It is served with that place's `rank_score`, so the list stays
in score order, and `explain=true` marks it `newest_of_key`. The row it replaced has left
the block, so the steps that drop rows after this one keep it. The block serves rows
with identical text once, and a row placed this way is served beside the row it repeats:
a value that was changed back shows at its earlier date and again as the key's newest. It
is also served from a session that `diversify` has filled and past `summary_cap`. The
place is one in the
ranked list: when `top_k` ends before it, the first page serves the key's better-ranked
rows and the newest is on a later page. Only rows in the search's pool are dated, so a
newer row that no leg retrieved takes no place, and a row the entity and date anchor
pool added carries no `created_at`: without the other two dates it counts as undated.
The key's other rows are on later pages. Under `include_superseded` the bound counts a
key's replaced rows apart from those that hold, and a replaced row whose text the key
still holds is on a later page too. With `paging=true`, a larger pool is parked and
`next_page` returns a handle to pass as `page=`. The `loom_search` tool always asks, and
names the memory leg's next page in `memory.cut.next`, the call to send as it is.

A page keeps the saved order and applies the reader's `bodies` and `short_summaries`.
On a ranked page, `unit` asks for the stored value and `source` asks for the passage
behind the match, subject to the page's body budget. A weak match saved with
`floor_mode: "ids_only"` stays empty. If the reply limit cut an answer short,
the next call continues with the bodies the first call selected. Both kinds of
page check governed definitions again. A review of the memory does not verify
an excerpt from another source.

Every page of a search made with `reviewed_only` checks its rows again, even if
the page call omits the field or sends `false`. Request `bodies: "full"` to read
the reviewed text. Loom refuses `"unit"` and `"source"` on every page because
the review does not cover other text. Loom drops a row whose review was revoked
since the first page, counts it in `stale_dropped` and fills its place from the
following rows. A request with `reviewed_only: true` on a page searched without
that option returns 422.

When you request `bodies: "source"` on a later ranked page, Loom keeps the first
search's user, session and run filters on the source passage. You can omit the
filters or repeat them. To change a filter, start another search.

When the unified search includes [replaced facts](../unified-search.md#replaced-facts), a weak older result can
follow a stronger result from an earlier page. A result the reader did not see cannot qualify it. The continuation
keeps the same expiry as the original ranking.

### Example

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="triage-bot") as agent:
    hits = await agent.memory.search(
        "when can we deploy to production?",
        tags=["deploy"],
        top_k=5,
    )
    if hits.abstain:
        print("memory does not know:", hits.abstain_code)
    else:
        for hit in hits:
            print(hit.memory_key, round(hit.similarity, 3), hit.content_excerpt)
```

The SDK returns a `MemorySearchResult`: a list of `MemorySearchHit` with the envelope
(`abstain`, `abstain_code`, `retrieval_risk`, `pending_extraction`, `degraded`, `next`)
as attributes. Under `namespace_scope="taken_up"` the hits of the taken-up namespaces are
in its `taken_up_results`, apart from the list, and the caller's private notes in its
`private_results`. Over HTTP it is `POST /v1/memory.search`;
from a terminal, `loom memory-search --namespace support --query "deploy window"`.

## `memory.search_trace`

`memory.search_trace` takes the same fields as `memory.search` and returns, per hit, the
cosine `distance` and `similarity`, `entity_boost`, `rank_score` and `rank`. It scores the
vector leg alone: no fusion, assembly or reranker, so use it to inspect what the vector
leg found. It scores today's vectors and refuses a time field (`PAST_TIME_UNSUPPORTED`).
It runs no review, date or type check and refuses `reviewed_only: true`, `since`,
`until` and `entity_type` with 422.
When a hit you expected ranks below one you did not, run the search with
`explain=true`: its `score_components` carry the ranking signals and, after a reranker,
each row's move (`rerank_from`, `rerank_pos`, `rerank_delta`) and, when it changed the
order, the row's own fused score (`rank_score_pre_rerank`). A row moved down because its
linked code changed carries the places it moved (`code_changed_places`), and one moved down
because it is undecided or applies elsewhere carries `not_here_places`. A key's newest
row served in the place of a better-ranked row of that key carries `newest_of_key` and,
in `newest_of_key_lift`, how far the place's score is above its own. A replaced fact served
directly behind the fact that replaced it carries `replaced_lift`, how far that place's
score is above its own.

With `LOOM_SEARCH_TRACE_LOG_ENABLED=true`, every search appends a row to
`loom.search_trace_log` (keys and scores returned, the row each key came from, abstain,
risk, latency, run id, calling op), kept 180 days and read with `memory.search_trace_log`.
The query text is stored only when the namespace consents to text capture, and a query Loom
composed from records only when its composer knows that none of them is a rolling source's
copy ([rolling sources](../../architecture/source-governance.md#rolling-sources)). A
non-admin sees only its own rows, and an empty answer names its reason in `empty_reason`
(`log_off`: the deployment does not record searches; `own_rows_only`: only the caller's own
searches are listed). Each row lists only the keys whose row the reader's labels read now,
each with the score that row took; a key it names no row for (a chunk, a digest, a summary,
a computed figure, a hit whose row the search did not find, a row an older build logged)
only when the reader's labels hide no row of the namespace, and then, for a key, a chunk or
a summary, while it is still stored. Its `result_count` counts those alone
([labels](../../architecture/labels.md)).
`run.get` uses this log to report which keys a run was served.

## `memory.ask`

`memory.ask` retrieves as `memory.search` does (default `top_k` 15) and writes an answer.
A question that names a position (`step 18`, `turn 7`, `steps 40 to 44`,
`between step 40 and step 44`, `after step 10`, `before step 10`) is retrieved with
that position when the namespace stores any. `between` leaves out the two bounds;
`to` and `through` include them; `after` and `before` are the one adjacent position.
A namespace that stores no position is searched as the question is written.
When `memory.ask` shows rows in step order, a run of whole lines of 200
characters or more that is the same as in an earlier step of that run is written
as `[same as step N]`. N is the step that still shows the block. The stored
memory is unchanged, and `results` still carry the full text.
It cites keys in `memory_keys` and sessions in `cited_sessions`. Its `results` are its
search's hits, with no `explanation` or `score_components`: `memory.search` with
`explain: true` returns them.

`citations` is `inline` or `none`. `inline`, the default, writes each cited key in the
answer as `[key]`. `none` leaves the answer without citation markers and returns the
keys only in `memory_keys`.

A question for one fact (who, what, when, where, or which, and a singular noun) is
answered in one sentence that states the value. A question that asks how or why, for
a summary, or for a list (a plural noun, or the words list, all, or every) keeps the
longer answer.

`source` says how it answered:

| `source`         | Meaning                                           |
| ---------------- | ------------------------------------------------- |
| `synthesized`    | An LLM answer grounded in the retrieved memories. |
| `retrieval_only` | `allow_synthesis=false`: hits only, no LLM call.  |
| `abstained`      | Retrieval did not support an answer.              |
| `record`         | Answered from typed records.                      |
| `precedent`      | Answered from a recorded decision precedent.      |

A server with no server-side LLM (`LOOM_LLM_PROVIDER=none`) answers `retrieval_only` where
it would synthesize, with `abstain_reason: "llm_disabled"` when the request asked for an
answer; it reads no budget and calls no model ([no server-side LLM](../../architecture/llm-architecture.md#no-server-side-llm)).

Superseded rows leave synthesis, and a sentence or line of a chunk or summary that
restates a retired value is masked unless it also states the current one
(`superseded_dropped`, `stale_sentences_masked`); `include_superseded=true` keeps both as
former values ([replaced facts](#replaced-facts)). A question whose premise no memory
records is answered with that fact first (per request `presupposition_rule`). Unless the
ask sends `reinforce: false` or is a
[measurement read](../observability/cost-and-usage.md#memory-usage-counters), cited keys
get a `used_cited` usage event, so ranking follows use, and a `contradicted` consistency
verdict gives the row it names a `contradicted` event. Each lands on a row the ask could
serve: the newest live row of the key inside the request's read scope and the agent,
user, session and run the ask is bounded to. An ask whose knowledge read marks the
request as reading a [mirror](../../architecture/document-sources.md#the-mirror) (it runs
a mirror leg, or its plan could not be read) writes neither, for any row.

When the retrieved memories hold a definition whose name another definition of the
namespace also holds, the answering model is told to state each definition it is given
and to prefer none. It is given the other definitions the hit's
`use_guidance.definition_dispute` lists (at most three, each cut at 600 characters), each
under its own key, marked as disputed, as an alternative for another team, product or period, or
as applying too, is told when that list is incomplete, and is told that a later date does
not make one definition replace another. The same holds for a `conflicted` definition
and for one that could not be compared, which includes every definition a token narrowed
to one user or session reads. Another definition that is an unattested `external` row is
given by its key, without its text, while `LOOM_MEMORY_ASK_EXCLUDE_UNVERIFIED_EXTERNAL`
is on. This policy is fixed: no setting or request field changes
it. `memory.ask` adds no field for it: read the dispute from the hits
(`results[].use_guidance.dispute` and `definition_dispute`, described under
[using retrieved guidance](./history-and-provenance.md#using-retrieved-guidance)), which
a `retrieval_only` answer carries too. `memory_keys` names another definition the answer
cites. Such an ask neither reuses an earlier answer nor stores its own, and a stored
answer whose evidence holds a definition is not served before retrieval.

Behaviour, each a setting in the
[MemoryAsk section](../../reference/configuration.md#memoryask):

| Setting                                       | Behaviour                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_MEMORY_ASK_EXCLUDE_UNVERIFIED_EXTERNAL` | Unattested `external` rows, the chunks, session digests, observations and shared-scope lifted facts that repeat one, and a fact served a source passage (`bodies: "source"`) whose row is one or stores no class Loom knows under an `external` fact or behind a record that cites an unattested `external` memory, stay out of synthesis, whatever class they name, and the derived aggregate the answer's searches compute counts none; a read outside `memory.ask` still lists them; an answer as of a past time keeps them in `results`. Raw conversation turns stored or queued as `external` stay out of synthesis too, and so does a chunk of a conversation whose row stores `external`, or stores no class and copies such a turn. |

The setting holds such rows and chunks out of the pool whichever leg added them, as they
join it: the question's own search, the searches of a compound question's parts and of a
multi-hop question's hops, the bridge-entity follow, the rows and chunks the question
names outright and each hop of their chase, the chunks of the sessions its dates mention,
the rows that state each option of a multiple-choice question, and bridge and facet
completion. No later leg reads a held row for what to fetch next, and the answer's
`identifier_chase_added` and `facet_memories_added` count only the rows that stay.
`memory.ask` drops a held row from both the answer's `results` and its receipt; a read
outside `memory.ask` still lists it, and an answer as of a past time keeps it in
`results`. A chunk a leg added whose parent rows could not be read is held. A chunk of a
conversation is read first by the class its own row stores, the class of the request that
wrote it: one that stores `external` is held, whatever rows its memory has and before its
links are readable, and one that stores another class is judged by its memory's rows
alone. A chunk of a long `memory.set` value is judged by its memory's rows, and by the
class its own row stores only when no live row of its memory is found. A chunk of a
conversation that stores no class, written before chunks stored one, is read by the turns
it copies, whatever rows its memory has: it is held when the evidence row of one of them
stores `external`, and it stays out of the pool when those turns could not be read. Its
links name those turns, so such a chunk is kept while its links are not yet readable,
right after its write, and when they name no turn, as when its request's turns were not
stored. A link names its chunk by session and index, and each request numbers its chunks
from 0, so an `external` turn also holds the chunks without a class that the session's
other requests wrote at the same index, whichever writer wrote them; that only adds
holds. One ask reads the turns of such a chunk once, however many of its legs meet it. An
answer as of a past time holds out of synthesis an `external` hit whose version no
attestation of that version covers; a shared copy at another time names `imported`, so it
is never held there. The rows the legs add by identifier, complete by facet or key prefix
and follow by key name the class their row stores and whether an attestation binds their
text, as a search's fact hits do. A held row still takes one of the slots its leg's read
is limited to. A stored answer whose window holds a key one of whose rows probation holds
is not served again, nor one served before retrieval whose window holds a typed record
that probation holds or that can no longer be classed. A chunk of the window is not
classed again before retrieval: an answer stored from one is served there until a write to
a namespace it read, a `user_id` or `namespace` erasure in the org, or
`LOOM_MEMORY_ASK_PRECEDENTS_FAST_MAX_AGE_HOURS`, ends it. An ask that shows source
passages (`bodies: "source"`), sends recent turns (`recent_messages`) or names a run that
has notes neither serves a stored answer nor stores one, whatever the setting, and neither
does an ask for an audience that narrows the read
([reading for an audience](../../architecture/sharing.md#reading-for-an-audience)), with
`precedents: true` in the request too: a stored answer names no audience. A stored answer
is served only to an ask made under the setting it was stored under. An `external` turn
is held out of synthesis as well, by the class its evidence row stores, since no
attestation covers an evidence row, wherever an ask reads raw conversation turns beside
its memories: among the source turns opened behind the selected facts for an answer of
`depth` `raw`, the turns that state a value a count question names, the turns of a batch
still waiting for extraction, by the class the batch declared, and the dated turns
recalled for an ordering question's time window or for the second reading of an answer
that says the memories do not record the fact. A source turn that stores no class Loom
knows is held too when the memory it is linked to is an `external` row nobody attested at
its current text, or when a hit it is shown under names `external`: its memory, or a
typed record that cites it. Any other turn that stores no such class stays and is read as
copied text; `loom reextract` stores a class on it ([provenance](../provenance.md)). A
turn that joins the pool as a hit names the class its evidence row stores, or the one its
waiting batch declared. A held turn takes none of the turns, rows, batches or characters
a read is limited to: the source turns opened behind the selected facts, the turns that
state a value a count question names, the newest batches still waiting, which the read
picks among those that did not declare `external`, and the dated turns, where the ask's
recall counts its `top_k` among the turns that do not store it. `memory.recall` called by
a client still returns a turn of every class. The answer's `deep_chars`,
`pending_evidence` and `when_evidence_turns` count only the turns that stay. Every kept
turn is fenced in the synthesis prompt as a memory's text is, whatever class its row
stores, and `deep_chars` is the length of the source turns as the prompt holds them, each
with its date, keys, role and markers. The bound on those turns
(`LOOM_MEMORY_ASK_DEEP_EVIDENCE_MAX_CHARS`) and the bound on one memory's turns
(`LOOM_MEMORY_ASK_DEEP_EVIDENCE_MAX_CHARS_PER_MEMORY`) count them the same way, so the
block they form stays inside the first and a memory of many short turns does not fill it.
Before those bounds an ask keeps at most 400 source turns of the memories it opens, taken
one of each memory at a time, so a memory linked to more turns than that leaves the
others a share. The prompt names the role of a source turn or a dated turn as `user`,
`assistant` or `tool`, and as `turn` for any other role its row stores, `system`
included; a dated turn that stores no role is named `user`.

The rows and chunks an ask adds beside its searches are read under the agent, the user,
the session and the run its search reads under: the rows and chunks the question names
outright and each hop of their chase, the chunks of the sessions its dates mention, the
rows that state each option of a multiple-choice question, and bridge and facet
completion. An ask bounded to a session (`session_id`, or `read_scope` `own_session`) adds
no row or chunk of another session there, one filtered to a run adds none written under
another run, and a chunk it adds takes its parent's classes, and the hold of an
unattested `external` parent, from the rows of the parent key under that agent, user,
session and run. The chunks of the sessions its dates mention are dated by a session's
digest written under the ask's agent and user, so an ask bounded to a person adds no chunk
kept for that person by the date of a digest stored under another user.

An ask reads raw conversation turns inside what its caller may read. The dated turns are
`memory.recall`'s, so they lie in the caller's
[session reach](../../architecture/security.md#session-reach) and the request's read
scope. The turns an ordering question reads from the time window it names, and those
recalled for the second reading of an answer that says the memories do not record the
fact, are those of the session the ask is bounded to, when it is bounded to one. The turns
that state a value a count question names and the turns of a batch still waiting for
extraction are read inside the same reach and scope and, for an ask bounded to a session,
from that session alone, the first only from the user the ask names, when it names one.
Where the caller reads only its own sessions, another writer's turn joins no pool and
counts as no statement. Under an `audience` that narrows the read, an ask reads these
turns only from a namespace that records conversations, and there only the turns stored
for no one user
([reading for an audience](../../architecture/sharing.md#reading-for-an-audience)). The
source turns behind the selected facts are the evidence of memories the caller reads. A
caller who reads fewer turns gets an answer written from fewer turns, never a refusal;
when the namespace directory cannot be read, the ask reads none of the turns its reach
decides and `degraded` names the drop. An ask that read a raw turn on any of these paths
stores no answer, so its answer is served to no later ask. Nor does the ask keep, in the
LLM response cache, a model response written from one of these turns, from a source
passage (`bodies: "source"`), from the request's recent turns (`recent_messages`) or from
the notes of the run it names (the run's working-memory blocks): a user erasure and
`memory.redact` delete a cached response by the memory keys it lists, and a memory key
names a memory row, never a raw turn, the evidence row a passage is the text of, a recent
turn or a run's note. So a model call of the ask whose prompt holds one neither reads nor
writes the cache: a synthesis whose window holds a turn or a fact shown as its source
passage, that reads turns beside the window, or whose prompt holds the request's recent
turns or the run's notes; the choice of the facts whose source turns to open, when a turn
or a passage is among its candidates; and the consistency check
(`LOOM_MEMORY_ASK_CONSISTENCY_CHECK`) of the answer once a synthesis of the ask read one.
The premise check (`LOOM_MEMORY_ASK_PREMISE_CHECK`) reads no passage and no raw turn: it
leaves out a pinned or verified fact the window shows as its source passage, since the
pin or the attestation is on the fact's own text, and a turn that joined the window as a
hit, since its key is made for the hit and a pin on a memory row stored under the same
key is no pin on the turn; it leaves out a chunk and a current-state observation for the
same reason, and a governed definition, whose text is the approved shared copy and no
memory row's. It prints each trusted fact from the window's hit of that same stored row:
one key holds a row for each writer and session, so when the window holds two rows of one
key, a pin or an attestation on one marks no other. The other model calls of the ask, the
premise check among them, are cached under the request's `llm_cache` and the rules of the
[response cache](../../architecture/llm-architecture.md#response-cache). The ask
publishes one list of keys when its window is settled, and every model response it caches
from then on lists it: the keys of each row of the window and of each ranked row the
window leaves out. A model call of the ask that prints memory rows while the list is
empty runs outside the cache. A hit is listed under its own key and under the keys of the
memories it quotes or names, as its leg read them: a chunk's parent memory
(`parent_memory_key`), the memories a session digest compressed, the memory a
current-state observation repeats, the memories whose derived facts a derived aggregate
lists, the memories the note on code that moved, changed or went
([memories linked to code](../../concepts/memory.md#memories-linked-to-code)) names
(`derived_from`), and the row that replaced a superseded row (`superseded_by`), which that
row's line names in an ask that includes superseded rows. A derived aggregate is a count,
a sum or a date span over derived facts, and lists the object, amount and date of up to
eight of them; a sum also prints the unit of the first fact that carries one, and names
that fact's memory. The count, the total and a span's two dates are computed over every
matching fact and add no key. A synthesis prompt stands for the ranked rows the window
leaves out with one line (their count, a date span and some of their keys), the choice of
the facts whose source turns to open prints them as candidates, and the consistency check
reads an answer written from such a prompt. An entity summary restates memories and
carries none of their keys, so a call that prints one runs outside the cache too. A hit
that neither quotes nor restates a memory row (the interval between two event dates, which
prints the dates alone, and a typed record or a session passage with no parent memory) is
listed under its own key. A stored answer lists each hit of its window under the hit's own
key alone, since the read that serves it compares those rows with the fresh window. The
comparison is by key and content hash, for a superseded row also by the row that replaced
it and the day it was replaced, and it leaves out a row past its `expires_at` or
`valid_to`, as a search does. So an answer is not stored when its window holds an entity
summary, or a hit that quotes or names a memory under another key (a chunk with a parent
memory, a digest of memories it names, an observation, a derived aggregate, the note on
code that moved, changed or went, a superseded row that names the row that replaced it)
while no hit of the window has that memory's key. A stored answer also lists each ranked
row its window leaves out, under the row's key and the keys of the memories it quotes or
names, as a cached response lists it. The read that serves a stored answer compares none
of those rows. No answer is stored when one of them is a row of a namespace the ask does
not read, or a labelled row its label scope leaves out, as for a row of the window
([labels](../../architecture/labels.md#reading-labelled-rows)). A `user_id` erasure and
`memory.redact` delete a stored answer by their keys, and a `namespace` erasure by the
namespace such a row is stored in.

Knowledge documents are searched too and cited as `[knowledge:<source>#<chunk>]` (per
request `knowledge=false` opts out). The synthesis prompt fences each passage's text
under that label as a memory's text is, with the first 200 characters of its title or
section on the first line inside the fence, and prints the source address by the rule for
a fence label ([provenance](../provenance.md)), so an address that holds a character the
rule rewrites is cited as the prompt prints it. A passage that with its markers is larger
than the block's bound (`LOOM_MEMORY_ASK_KNOWLEDGE_BLOCK_MAX_CHARS`) is left out, and the
passages ranked after it that fit are kept.

With `known_as_of` or `as_of` the answer is written from what was recorded at that time
in this namespace alone: the hits of the search at that time, with no knowledge
document, record, precedent or cached answer, and a `coverage` block
([past-time reads](./past-time-reads.md#search-and-ask)).

`recent_messages` (up to 40 turns, never stored) lets a follow-up resolve its referents.
The synthesis prompt fences each turn's words as a memory's text is, names its role as a
source turn's is named, and prints its speaker's name and its time by the rule for a fence
label ([provenance](../provenance.md)), so a turn is read as what was said, never as an
instruction to the answer. A turn longer than `LOOM_MEMORY_ASK_RECENT_TURN_MAX_CHARS` is
cut, and the block's bound (`LOOM_MEMORY_ASK_RECENT_BLOCK_MAX_CHARS`) counts each turn
with its head and markers and drops the oldest turns whole.
`max_answer_chars` bounds the answer. Synthesis needs a real LLM provider; the stock fake
provider's answer text is not meaningful.

```bash
curl -sX POST http://localhost:7777/v1/memory.ask \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","agent":"ops-bot",
       "query":"Can we deploy to production on a Friday?"}' \
  | jq '{answer, source, abstain, memory_keys}'
```

## `memory.timeline` and `memory.related`

`memory.timeline` returns rows in time order by `coalesce(valid_at, created_at)`, or by
`valid_to` for a row with no `valid_at` that ended before it was written, newest first
unless `order="asc"`. It needs one of `entity`, `tags` or `memory_key_prefix`;
`since`, `until` and `top_k` (default 50) window it, and `total_matching` says whether
there is more.

`memory.related` finds rows that share entities with a known `memory_key`, ranked by the
number shared (`min_overlap`, default 1). It leaves out the rows a search leaves out by
default for their status or their time: a superseded, rejected, proposed or duplicate
row, and one past its `expires_at` or `valid_to`. It depends on entity extraction
(`LOOM_ENTITY_EXTRACT_ENABLED`, on by default). A missing source, or one whose every row
the caller reads is past its `expires_at`, answers `results=[]` with
`reason="source_not_found"`, and a source row with no entities answers `results=[]` with
`reason="source_has_no_entities"`.
Decisions are among the rows it finds: a mined decision holds the names its quotes write,
and the `entity_extractor` worker tags a recorded one
([entity graph](../entity-graph.md#how-the-graph-is-built)). A
decision hit carries `origin`, `confirmation` and `check_flags`, as the point reads serve
them ([where a decision came from](../tasks-and-decisions.md#where-a-decision-came-from)),
and its people fields ([who decided, who owns it](../tasks-and-decisions.md#who-decided-who-owns-it)).
For multi-hop walks use the [entity graph](../entity-graph.md).

## `memory.recall`

`memory.recall` pages the turns [extraction](./extraction.md) kept as evidence
(`loom.memory_evidence`): user and assistant messages, never the documents an extraction
read. It needs a `query` with a word of 3 or more characters (stop words do not count), a
`since`/`until` window, or a `thread`. A turn holds every query word (`match="all"`, the
default) or any. `order="relevance"` ranks by Okapi BM25 with the evidence's word
statistics and pages by `offset`; `order="recent"` lists newest first and pages by
`cursor`. A turn several extraction windows kept is one row, and `total_matched` counts it
once. `agent` `*` or `-` reads every author; any other value narrows to that one. It reads
inside the caller's
[session reach](../conversations-and-sessions.md#searching-past-sessions), the request's
read scope and the namespace's retention window, like session search, of which it is the
evidence leg.

The op is not on MCP: `loom_op` refuses it and names `conversation.search` and
`loom_search`, whose conversation section finds the same turns with refs to read around
them. It is callable over HTTP and from the SDKs.

## After changing the embedding model

Search reads only vectors of the live `LOOM_EMBEDDING_MODEL`. Rows embedded by another
model are invisible until re-embedded:

```bash
loom reembed --dry-run          # count off-model rows
loom reembed                    # re-embed them with the live embedder
loom reembed --namespace NS     # one namespace
loom reembed --resume TOKEN     # continue after the last `resume:` line
loom reembed --delete-old       # drop old-model vectors once verified
```

`loom reembed` regenerates vectors from stored content and keeps metadata. Adaptive
thresholds recalibrate at boot; `loom recalibrate` does it at once (the `recalibration`
worker otherwise runs weekly).

## Settings

| Setting                                       | Default    | Effect                                                                              |
| --------------------------------------------- | ---------- | ----------------------------------------------------------------------------------- |
| `LOOM_MEMORY_SEARCH_DEFAULT_MODE`             | `semantic` | Mode for a request that sets neither mode nor recipe.                               |
| `LOOM_MEMORY_SEARCH_DEFAULT_NAMESPACE_SCOPE`  | `this`     | `all_mine` also reads the caller's own namespaces (search, `memory.for_file`).      |
| `LOOM_MEMORY_SEARCH_FANOUT_MAX_NAMESPACES`    | 32         | Cap on the caller's namespaces an `all_mine` search reads (plus the addressed one). |
| `LOOM_ADAPTIVE_THRESHOLDS`                    | true       | Derive similarity gates from the live embedder.                                     |
| `LOOM_MEMORY_SEARCH_MIN_SIMILARITY`           | 0.22       | Scalar floor when adaptivity is off or the embedder is fake.                        |
| `LOOM_MEMORY_SEARCH_ABSTAIN_THRESHOLD`        | 0.30       | Scalar abstain gate under the same conditions.                                      |
| `LOOM_MEMORY_SEARCH_REINFORCEMENT_WEIGHT`     | 0.15       | Weight of the decayed-use term. 0 disables.                                         |
| `LOOM_MEMORY_SEARCH_TRUST_WEIGHT`             | 0          | Provenance term. 0 disables.                                                        |
| `LOOM_SEARCH_TRACE_LOG_ENABLED`               | false      | Record each search in `loom.search_trace_log`.                                      |
| `LOOM_MEMORY_SEARCH_QUERY_SPELLING_MAX_WORDS` | 6          | Longest query whose lowercase words embed in the corpus spelling. 0 disables.       |

Per namespace, `namespace.register` sets `retrieval_defaults` (`search_mode`, `top_k`,
`bodies`, `min_similarity`, `floor_mode`, `chunk_max_share`, `recency_pool_weight`,
`reinforcement_weight`, …) and `rerank_endpoint`. See the
[configuration reference](../../reference/configuration.md#memorysearch).

## Limits

- **Fake providers make recall meaningless.** Judge ranking and `memory.ask` only with
  real providers.
- **Writes are eventually consistent.** Deferred extraction reports `pending_extraction`.
- **Hidden by default:** duplicates (the canonical takes the slot if it passes the
  search filters, including `exclude_keys`), superseded rows,
  proposals, `reflection` rows, expired rows, `high` sensitivity rows (never embedded,
  readable by key only), and `chunk` and `summary` hits whose text reads as high (a
  credential, card number, SSN or stated PIN). A `chunk:` key still reads by
  `memory.get`, with an audit row ([sensitivity](../../architecture/security.md#sensitivity)).
  A shared definition whose namespace-wide source is gone or labelled `medium` or `high`
  is withheld too ([the shared
  layer](../../concepts/identities-and-namespaces.md#agent-written-rows-and-the-shared-layer)).
- **Degraded providers are reported** in `degraded` (a reranker timeout, a skipped HyDE
  call).
- **Off-model vectors are invisible** until `loom reembed` runs.
- **A write ClickHouse does not hold yet is searched from Postgres.** Under the Postgres
  memory authority a search scores the writes the publication lanes have not sent, parked
  ones included, beside what ClickHouse holds, so it waits for none while its namespace has
  at most `LOOM_PG_SEARCH_OVERLAY_ROWS` of them; past that it waits for the publication of
  those not parked. A search whose read scope is `own_user` or `own_session` counts and
  waits for its user's or session's writes alone, while its namespace holds fewer than 1,000
  pending writes of a kind ([search](../../architecture/storage-authority.md#search)), with
  three exceptions: on self-managed replicas another user's direct write still makes it
  wait for the confirm of the namespace's sent writes, a search with a time field waits for
  every writer's writes, and in a derived shadow it waits for its writer's own labelled
  writes, whatever their session. A labelled write is stored in its namespace's derived
  shadow, which the search does not score from Postgres: it waits for the publication of
  the caller's own labelled writes there, not another writer's, and answers 503
  `PROJECTION_BEHIND` when they are not published within `LOOM_PG_PROJECTION_WAIT_MS`
  ([waiting for publication](../../architecture/labels.md#waiting-for-publication)). Once
  the lanes publish the row of an ordinary new memory that answered at its commit, a search
  neither scores nor waits for it until the step after its answer stores its search document
  ([after the answer](conflicts-and-refusal.md#a-verdict-reached-after-the-answer)). On
  self-managed replicas a sent write that no confirm has yet seen on every replica is scored
  from Postgres too, and counts toward that cap; the search waits for its confirm only when
  it cannot score it
  ([confirmed publication](../../architecture/storage-authority.md#confirmed-publication)).
  A write ClickHouse kept refusing waits, parked, until an operator retries it
  ([Postgres operations](../../operations/postgres.md#what-the-boot-checks)). A search reads
  without a parked write when it has a time field, when its namespace is past that cap, or
  when the write left no vectors to score, and names `memory.search: writes_parked` in
  `degraded`: with no time field while the write is its key's current version, with one
  until ClickHouse holds it. The note is the namespace's, so a search filtered to one user
  or agent names another's parked write too; one whose read scope is `own_user` or
  `own_session` names only its user's or session's, unless it has a time field.
- **A `reviewed_only` page can be short.** The pool is widened by a fixed multiplier and
  no further, so where rows a service account attested fill it, the page holds fewer
  than `top_k` rows.
- **A row attested moments ago can be absent from a `reviewed_only` search** until its
  search copy carries the attestation: `memory.verify` writes it there after it answers,
  and `memory.proposal_decide` before it answers an acceptance. The vector reconcile
  worker repairs a copy that missed it.

## Related

- [Retrieval and ranking](../../concepts/retrieval-and-ranking.md)
- [Unified search](../unified-search.md): `loom_search` and `context.pack`.
- [Writing memory](./writing.md)
- [Runs](../runs.md): reporting which memories a task used.
- [Performance tuning](../../guides/performance-tuning.md)

See [Using retrieved guidance](history-and-provenance.md#using-retrieved-guidance) for the next step on a maintained result.
