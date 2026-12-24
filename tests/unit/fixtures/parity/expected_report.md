# The parity fixture's expected report, by hand

`expected_report.json` is the replay of `recording.jsonl` and `idmap.csv` against the
answers in `answers.json`, at k = 3, with the tokens `bot`, `person` and `reference`
mapped. Every number below is worked out from the inputs; the request ids in the JSON
follow `request_id` (`parity-` and the first 24 hex digits of the sha256 of the inputs'
digest, the phase, the label and the key).

## Inputs

- 24 queries: s1-s4 `semantic`, i1-i4 `identifier_only`, m1-m4
  `identifier_with_meaning`, w1-w4 `all_words`, f1-f4 `filter_heavy`, c1-c4
  `chat_history`. Queries 1 and 2 of each class are `bot`'s, 3 and 4 `person`'s.
- Namespace `docs`, but `chat` for the chat class; c2 reads `chat` and `chat-old`.
- Every query was recorded at 2026-11-02T10:00:00Z except s3, at 2026-10-01T08:30:00Z.
- Each query ranked `<q>-a`, `<q>-b`, `<q>-c` (m1 only `a` and `b`), mapped to
  `doc:<q>-a` and so on. A query not named below finds `[a, b, c]` and reads all three.

| Query | Set-up                                                                          | Loom's documents      |
| ----- | ------------------------------------------------------------------------------- | --------------------- |
| s1    | `a` answers two passages                                                        | [a, b, c] once folded |
| s2    | `c` is `excluded`, reason `policy`, and not found; a `retention_window` gap     | [a, x, b]             |
| i2    | identifier `x-ab-12`; `z`'s passage holds `x-ab-123`                            | [a, b, z]             |
| m1    | identifier `svc:alpha-7`; `d`'s passage holds `svc:alpha-7.5`                   | [a, b, d]             |
| m3    | `c` is waived and not found                                                     | [a, b]                |
| w2    | `c` was deleted upstream (`exists: false`)                                      | [a, b]                |
| f1    | filters `contains` and `contains_whole`; the answer ignores `contains_whole`    | not compared          |
| f2    | `c` has no map row; its link is hit `u`'s `source_link`                         | [a, b, u]             |
| f3    | filter `owner`, which the replay does not send                                  | no search             |
| f4    | `c` is not found under `person` and found under `reference`                     | [a, b]                |
| c2    | `chat` answers [a, b], `chat-old` answers [c]; the map names `chat-old` for `c` | [a, c, b]             |

## Phase 1

A hit is `present` when its token reads it, else `excluded` (map state), `waived`,
`not_readable` (only the reference token reads it), or `not_found`; `deleted_upstream` and
`unmapped` are never read. A hit not present whose map row names a reason is counted under
`reasons` as `<state>/<reason>`: `excluded/policy` 1 in bot / semantic, and none elsewhere.
No read names a gap, so every `not_found_gaps` is empty.

| Cell                             | Hits      | Present   | Other                             |
| -------------------------------- | --------- | --------- | --------------------------------- |
| bot / semantic                   | 3 + 3 = 6 | 3 + 2 = 5 | s2-c excluded, reason `policy`    |
| person / semantic                | 6         | 6         |                                   |
| bot / identifier_only            | 6         | 6         |                                   |
| person / identifier_only         | 6         | 6         |                                   |
| bot / identifier_with_meaning    | 2 + 3 = 5 | 5         |                                   |
| person / identifier_with_meaning | 6         | 5         | m3-c waived                       |
| bot / all_words                  | 6         | 5         | w2-c deleted upstream             |
| person / all_words               | 6         | 6         |                                   |
| bot / filter_heavy               | 6         | 5         | f2-c unmapped                     |
| person / filter_heavy            | 6         | 5         | f4-c not readable, one reach loss |
| bot / chat_history               | 6         | 6         | c2-c found in `chat-old`          |
| person / chat_history            | 6         | 6         |                                   |

## Phase 2

E is the query's first three hits that are present, not found or not readable; L is
Loom's first three documents. recall = |E ∩ L| / |E|, overlap = |E ∩ L[:|E|]| / |E|, and
RBO is the extrapolated rank-biased overlap at p = 0.9. A gap a search's coverage block
names is counted under the cell's `gaps` and changes no measure.

| Query     | E         | L         | recall       | overlap      | RBO   |
| --------- | --------- | --------- | ------------ | ------------ | ----- |
| s2        | [a, b]    | [a, x, b] | 2/2 = 1.0    | 1/2 = 0.5    | 0.82  |
| i2        | [a, b, c] | [a, b, z] | 2/3 = 0.6667 | 2/3 = 0.6667 | 0.73  |
| m1        | [a, b]    | [a, b, d] | 1.0          | 1.0          | 1.0   |
| m3        | [a, b]    | [a, b]    | 1.0          | 1.0          | 1.0   |
| w2        | [a, b]    | [a, b]    | 1.0          | 1.0          | 1.0   |
| f2        | [a, b]    | [a, b, u] | 1.0          | 1.0          | 1.0   |
| f4        | [a, b, c] | [a, b]    | 2/3 = 0.6667 | 2/3 = 0.6667 | 1.0   |
| c2        | [a, b, c] | [a, c, b] | 1.0          | 1.0          | 0.955 |
| any other | [a, b, c] | [a, b, c] | 1.0          | 1.0          | 1.0   |

RBO, p = 0.9, X_d the overlap at depth d, s and l the shorter and longer lengths:
`(1 - p) / p · (Σ_{d ≤ l} X_d / d · p^d + Σ_{s < d ≤ l} X_s (d - s) / (s d) · p^d) +
((X_l - X_s) / l + X_s / s) · p^l`.

- s2, [a, b] against [a, x, b]: X = 1, 1, 2; 1/9 · (0.9 + 0.405 + 0.486 + 0.1215) +
  (1/3 + 1/2) · 0.729 = 0.2125 + 0.6075 = 0.82.
- i2, [a, b, c] against [a, b, z]: X = 1, 2, 2; 1/9 · (0.9 + 0.81 + 0.486) + 2/3 · 0.729
  = 0.244 + 0.486 = 0.73.
- c2, [a, b, c] against [a, c, b]: X = 1, 1, 3; 1/9 · (0.9 + 0.405 + 0.729) + 0.729 =
  0.226 + 0.729 = 0.955.
- f4, [a, b, c] against [a, b]: X = 1, 2, 2 (s = 2, l = 3); 1/9 · (0.9 + 0.81 + 0.486 +
  2 · 1/6 · 0.729) + (0 + 1) · 0.729 = 0.271 + 0.729 = 1.0.
- m1, [a, b] against [a, b, d]: the same arithmetic as f4, 1.0.

| Cell                          | Measured | recall                 | overlap              | RBO                      | Also                                       |
| ----------------------------- | -------- | ---------------------- | -------------------- | ------------------------ | ------------------------------------------ |
| bot / semantic                | 2        | (1 + 1) / 2 = 1.0      | (1 + 0.5) / 2 = 0.75 | (1 + 0.82) / 2 = 0.91    | s2's search names a `retention_window` gap |
| bot / identifier_only         | 2        | (1 + 2/3) / 2 = 0.8333 | 0.8333               | (1 + 0.73) / 2 = 0.865   | miss i2-c at rank 3, decoy i2-z at rank 3  |
| bot / identifier_with_meaning | 2        | 1.0                    | 1.0                  | 1.0                      | decoy m1-d at rank 3                       |
| bot / filter_heavy            | 1        | 1.0                    | 1.0                  | 1.0                      | f1 not comparable; f2-c found by link      |
| person / filter_heavy         | 1        | 0.6667                 | 0.6667               | 1.0                      | f3 not comparable                          |
| bot / chat_history            | 2        | 1.0                    | 1.0                  | (1 + 0.955) / 2 = 0.9775 |                                            |
| every other cell              | 2        | 1.0                    | 1.0                  | 1.0                      |                                            |

## Gates

| Gate              | Cell                             | Value      | Threshold | Verdict |
| ----------------- | -------------------------------- | ---------- | --------- | ------- |
| identifier_recall | bot/identifier_only              | 0.8333     | 1.0       | fail    |
| identifier_recall | the three other identifier cells | 1.0        | 1.0       | pass    |
| literal_overlap   | bot/identifier_only              | 0.8333     | 0.95      | fail    |
| literal_overlap   | the five other literal cells     | 1.0        | 0.95      | pass    |
| unmapped          | all                              | 1 (f2-c)   | 0         | fail    |
| not_found         | all                              | 0          | 0         | pass    |
| reach_loss        | all                              | 1 (f4-c)   | 0         | fail    |
| not_comparable    | all                              | 2 (f1, f3) | 0         | fail    |

Five gates fail, so the verdict is `fail` and the run exits 1. Both decoys are listed and
no `decoys` gate runs without `--identifier-gate`. The signals below change no gate.

- `--classes semantic,all_words,chat_history` replays no identifier, unmapped, unreadable
  or filtered query: every gate passes, exit 0.
- `--classes identifier_with_meaning` passes; with `--identifier-gate` the `decoys` gate
  counts m1-d and fails, exit 1.

## Signals

Six check rows follow the queries, all recorded at 2026-11-02T10:00:00Z, and every one runs
whatever `--classes` or `--sample` asks. `ops.capabilities` lists `known_as_of` for
`knowledge.get` and `knowledge.search`, so the `knowledge.search` check sends it and its row
carries the recorded time. links-1 asks `knowledge.get` for links, which it reads only as they
stand now, so it reads the present, as `knowledge.query`, `entity.history` and `live.query`
do, and those rows say `live`. The `knowledge.search` check also sends `rerank: "none"`. No
answer is cut, so every row is `compared`.

| Check        | Principal | Read               | Loom's figure                                                           | Baseline                                               |
| ------------ | --------- | ------------------ | ----------------------------------------------------------------------- | ------------------------------------------------------ |
| links-1      | bot       | `knowledge.get`    | edges by `relation`: blocks 2, relates_to 2, duplicates 1               | blocks 2, cites 1, relates_to 3                        |
| facets-1     | person    | `knowledge.query`  | rows shipped 5, in_review 3, triage 1                                   | shipped 5, in_review 3, blocked 1                      |
| persons-1    | bot       | `entity.history`   | `entity:person/Ada.Lovelace`, `grace.hopper`, `Grace.Hopper`, `linus.t` | `ada.lovelace`, `GRACE.HOPPER`, `margaret.h`, `alan.t` |
| exposure-1   | person    | `knowledge.search` | 5 results                                                               | 6                                                      |
| named-read-1 | bot       | `live.query`       | (a, 10.0), (b, 7), keys in another order                                | (a, 10), (b, 7.0)                                      |
| named-read-2 | person    | `live.query`       | (c, 3), (d, 5)                                                          | (c, 3), (d, 4)                                         |

- links-1: four relations; blocks 2 - 2 = 0, cites 0 - 1 = -1, duplicates 1 - 0 = 1,
  relates_to 2 - 3 = -1, so 1 of 4 relations is equal.
- facets-1: Σ min = 5 + 3 + 0 + 0 = 8 and Σ max = 5 + 3 + 1 + 1 = 10, so agreement 0.8;
  triage is only in Loom and blocked only in the baseline.
- persons-1: folded to `entity:person/<key>` in lower case, Loom names 3 people (ada.lovelace,
  grace.hopper, linus.t) and the baseline 4; 2 match, so precision 2/3 = 0.6667 and recall
  2/4 = 0.5, with 1 only in Loom and 2 only in the baseline.
- exposure-1: 5 against 6, delta -1, ratio 5/6 = 0.8333.
- named-read-1: with keys sorted and whole numbers in one form, both sides hold the same two
  rows: equivalent, with equal digests.
- named-read-2: zone d's quota differs, so one row is only in Loom and one only in the
  baseline: not equivalent.

| Signal     | Checks | Compared | Headline                       |
| ---------- | ------ | -------- | ------------------------------ |
| links      | 1      | 1        | relations_equal 1, relations 4 |
| facets     | 1      | 1        | agreement 0.8                  |
| persons    | 1      | 1        | precision 0.6667, recall 0.5   |
| exposure   | 1      | 1        | equal 0                        |
| named_read | 2      | 2        | equivalent 1                   |

The report names no person, facet value or named-read cell; `--show-queries` adds Loom's
links by relation, the facet counts by value and the named-read rows that differ under each
row's `figures.detail`, and persons stay counts.
