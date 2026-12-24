# Import ClickGap memory

`loom import-clickgap` loads one SQLite export shape, a ClickGap `lessons` store, into a Loom
namespace; skip this page unless you have such an export. A lesson is a short, deduplicated
review memory with typed entities, categories, a kind, a per-row TTL and a `recall_count`.

Two commands do the work:

- `loom import-clickgap`: the importer (`server/cli/import_clickgap.py`), run where the `loom`
  CLI reaches ClickHouse (the server container or a clone with the server's `.env`).
- `python -m bench.clickgap_migration_validate`: the validator
  (`bench/clickgap_migration_validate.py`).

## What the importer preserves

| ClickGap                    | Loom                                                                    | Note                                                                                                                                                                                                                                                                            |
| --------------------------- | ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `lessons.text`              | `loom.memory.value` + embedded `content_excerpt`                        | the assertion is embedded; the reasoning is not                                                                                                                                                                                                                                 |
| `lessons.reasoning`         | `value_json.reasoning` (with `.text` = assertion)                       | `get` returns `value_json`, so the assertion travels with the reasoning, never concatenated into it                                                                                                                                                                             |
| `lessons.kind`              | `memory_type` (mostly 1:1) **+** tag `kind:<kind>`                      | `summary → episodic` (non-searchable): summaries stay reachable through `memory.get` / `memory.list` and the `kind:summary` tag but don't rank in `memory.search`. The `kind:<kind>` tag preserves the original taxonomy. See `_clickgap_memory_type` / `_CLICKGAP_TYPE_REMAP`. |
| `lessons.source`            | `source_trace='clickgap://<class>/<source>'` + tag `source:<class>`     | classes: pipeline / session / human / reviewer / eval                                                                                                                                                                                                                           |
| `lessons.created_at`        | `created_at`, `valid_at`, `temporal_anchor`                             | the original recording time, not the import time                                                                                                                                                                                                                                |
| `lessons.expires_at`        | `expires_at` **verbatim, per row**                                      | never recomputed from a global TTL                                                                                                                                                                                                                                              |
| `lessons.recall_count`      | `recall_count`                                                          | kept as a record; it ranks nothing ([recall signal](#recall-signal))                                                                                                                                                                                                            |
| `lessons.last_recalled_at`  | `last_recalled_at`                                                      | kept as a record                                                                                                                                                                                                                                                                |
| `lessons.evidence_count`    | `evidence_count`                                                        |                                                                                                                                                                                                                                                                                 |
| `lesson_entities`           | `entities` (bare) + `entity:<kind>:<text>` tags + `loom.entity_vectors` | the bare `entities` array drops the kind; the tag carries it                                                                                                                                                                                                                    |
| `lesson_categories` + items | `loom.categories` + `loom.memory_categories`                            | names case-folded before the deterministic `category_id`                                                                                                                                                                                                                        |
| `false_positive` lessons    | tag `polarity:negative`                                                 | suppression ("do NOT re-raise") memories                                                                                                                                                                                                                                        |
| human-attributed sources    | tag `pii:human-attributed`                                              | erasure-by-tag candidates                                                                                                                                                                                                                                                       |

**The import is idempotent.** `memory_key='lesson_<id>'` and a UUIDv5 `memory_id` (from
`clickgap://<org>/<namespace>/lesson/<id>`) are deterministic, and each run stamps one fresh
`version`. A re-import supersedes under `ReplacingMergeTree(version)` and the row count stays
the same.

A run over a lesson already imported keeps its pin, its review status, its character limit
and its [sensitivity label](../architecture/security.md#sensitivity), so a rejected lesson
stays rejected and one labelled `high` gets no vector. The stored rejection reason is kept
while the export holds the text that was rejected; a lesson imported with other text stores
none.
The run replaces the lesson's text, tags, entities and expiry with the export's and sets its
confidence to 1.0. A lesson that expired in Loom, as `loom memory prune --apply` expires one,
is imported again. A lesson stored with its `recall_count` as its score loses that score; if
it was used or recalled in Loom, the score stands until its next use or recall.

A lesson deleted in Loom is left out, and the run prints how many were: a deletion refuses
the text it removed for good ([memory consent](../architecture/memory-consent.md)). One whose
text was changed in Loom before the deletion is imported again with the export's text, unless
that holds the deleted one.

## 1. Dry-run

No writes. The dry run checks that every timestamp parses, prints the kind → type and TTL
crosstab and the category count, and probes the embedder so rows do not land unembedded.

```bash
loom import-clickgap \
  --sqlite ~/Downloads/clickgap-memory-YYYYMMDD/memory.db \
  --org <org> --namespace clickgap --dry-run
```

Confirm the crosstab matches the source and that the embedder is reachable. The dry run
reads no Loom store (ClickHouse or Postgres), so it loads no configuration saved in
Settings → Models & keys and probes the embedder the environment configures: where the key
is saved only there, it prints the embedder as `UNREACHABLE` with the missing key, and the
import, which loads that configuration, embeds with it.

## 2. Import

Use a **dedicated namespace** (`clickgap`) so rollback is a single `namespace.delete`. The
export carries no vectors, so every row is embedded on import with the live
`LOOM_EMBEDDING_MODEL`.

```bash
loom import-clickgap \
  --sqlite .../memory.db --org <org> --namespace clickgap --agent clickgap
```

Under the Postgres memory authority (`LOOM_STORAGE_AUTHORITY=postgres`), run it while a Loom
server of the deployment is up: each batch commits to Postgres and waits for the server's
publication lanes to send it to ClickHouse. With no server up, the first batch answers
`PUBLICATION_PENDING` after `LOOM_PG_PUBLISH_LEASE_SECONDS` and the import stops; what it
committed is published once a server starts, and a second run writes the rest.

`--agent` defaults to `clickgap`; `--batch-size` sets rows per ClickHouse insert (default
1000). The verification block at the end prints these, and fails the run (exit 1) only on
wrong-model embedding rows:

- live memory rows against the number of lessons imported;
- wrong-model embedding rows (must be 0);
- the permanent (no-TTL) row count;
- the highest `recall_count`, read back.

Before its first write the importer asks whether a
[required regression suite](../architecture/regression-suites.md#a-batch-write) of the
destination holds any lesson. If one does, it prints how many of the lessons are held,
writes nothing and exits 1. Record passing results for those lessons
(`knowledge.suites.submit_results`), or import into a namespace whose required suites do
not cover `lesson_` keys, then run it again.

`lesson_recalls` (the per-recall event log) is **not** imported by default: each lesson's
`recall_count` already holds its total. Pass `--seed-recall-events` only if you need the
per-event log in `loom.memory_usage_events` for analytics; it ranks nothing either.

> **Warning:** `--seed-recall-events` is additive and not idempotent: run it once, into a
> fresh namespace. It **drops `pr_number`**, because Loom usage events have no PR column.

## Recall signal

A `recall_count` says how often the source system showed a lesson, not whether the lesson
helped. Loom ranks no memory higher because it was shown, so the importer keeps the count and
`last_recalled_at` as a record, and every lesson starts at the score of a memory that nobody
has used yet. From there its score rises with reported use, citations and evidence, as every
memory's does ([retrieval and ranking](../concepts/retrieval-and-ranking.md)).

Loom therefore does **not** reproduce ClickGap's `recall_count DESC` ordering, in
`memory.search`, in `memory.list` by score or in the memory stack. If your workload depends on
that ordering, validate that the resulting order is acceptable (the validator reports
recall-order τ) before cutover.

## 3. Validate before cutover

The validator mints its own admin token with `server.auth.jwt.mint_token`, so it needs
`LOOM_JWT_SECRET` and an explicit `LOOM_BASE_URL`: there is no default target. Its probes
are evaluation reads (`auto_touch: false`, the `bench/_gate.py` measurement fields), so a
run records no recall usage on the imported lessons. They search in the deployment's
default mode.

> **Warning:** point it at a trusted endpoint. The probe queries are the lessons'
> assertions; the import data must not leave your infrastructure through a third-party
> embedder. `--show-queries` prints truncated probe text and is off by default for the same
> reason.

```bash
LOOM_BASE_URL=http://localhost:7777 LOOM_JWT_SECRET=... \
python -m bench.clickgap_migration_validate \
  --sqlite .../memory.db --org <org> --namespace clickgap --agent clickgap \
  --probes 200 --top-k 10 \
  --min-recall 0.90 --min-recallw 0.90
```

Each gate fails the run with a non-zero exit when set above 0 (0 = report only):

| Gate            | Measures                                                                                                                                                            |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--min-recall`  | Known-item recall@k: is the probe lesson itself in Loom's top k? Per-kind and per-entity-type breakdowns catch a single slice collapsing (a wrong type remap, say). |
| `--min-recallw` | Recall-weighted recall@k: each probe weighs by its `recall_count`, so missing a hot lesson costs more.                                                              |
| `--min-tau`     | Recall-order τ: Kendall agreement between Loom's order and `recall_count`. A diagnostic: the count ranks nothing in Loom, so don't expect a high τ.                 |

A failed search is reported and excluded from the ratios, never scored as a miss, and any
failed search makes the run exit non-zero, gates or not. A run with no computable τ prints `n/a` and
fails `--min-tau`.

Summaries (`summary → episodic`) are excluded from probes, since they are non-searchable by
design. Every other lesson of the export can be probed, and one that search does not serve
counts as a miss: one the import left out, labelled `high`, rejected in Loom or past its
expiry. `--seed` (default 42) makes the probe sample reproducible; `--concurrency`
(default 8) bounds concurrent searches.

## Use suppression memories

The `false_positive` lessons ("looks like a bug, do NOT re-raise") are the suppression
layer. They are searchable and carry the `polarity:negative` tag. A detector deciding
whether to raise a candidate finding runs a tag-filtered search over the finding's text:

```python
hits = await agent.memory.search(finding_text, tags=["polarity:negative"], top_k=5)
if hits and hits[0].similarity >= SUPPRESS_THRESHOLD:  # calibrate per embedder
    skip_or_downweight(finding)  # a known false positive
```

The `tags` filter applies to every retrieval leg (vector, lexical and the recency/confidence
backfill), so the result holds only suppressions
(`test_lexical_fallback_applies_caller_filters` in `tests/unit/test_memory_search_service.py`).
A leaked positive would hide a real finding.

Filter any kind the same way through its `kind:<kind>` tag: `tags=["kind:principle"]`, or
`tags=["kind:false_positive", "kind:maintainer_preference"]` for a multi-kind kill-list
(`tags` is an OR filter). `memory.search`'s `memory_type` parameter accepts only the coarse
types (`semantic`, `procedural`, `preference`, `reflection`, `decision`), so the full kind
taxonomy lives on tags.

## Roll back

- **Full revert:** `namespace.delete` on `clickgap` (admin; over MCP call it through
  `loom_op`). The import targets a dedicated namespace, so nothing else is removed.
- **Erasure or cohort scrub:** `erasure.request` with a namespace scope (checkpointed and
  resumed by the recovery worker), or erase only the `pii:human-attributed` rows for a
  maintainer's removal request ([retention and erasure](../features/memory/retention-and-erasure.md)).
- **Mapping fix:** re-run the importer. Deterministic keys and a higher `version` supersede
  the bad rows in place.

## Consolidate (optional, after validation)

If you compact entity-set near-duplicates, run `memory.consolidate` **after** validation.
The guards in `server/memory/app/consolidate.py` exclude **pinned** rows and never merge
across `memory_type` or across **polarity**, so a `false_positive` suppression can't be
absorbed into a positive observation, and a principle can't absorb an observation.

Keep `consolidation_enabled=false` on the namespace (`namespace.register`) so the
background consolidation worker doesn't consolidate ClickGap's already rolled-up `summary`
lessons a second time.

## Related

- [Writing memory](../features/memory/writing.md)
- [Retrieval and ranking](../concepts/retrieval-and-ranking.md)
- [Namespaces and sharing](../features/namespaces-and-sharing.md)
