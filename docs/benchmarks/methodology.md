# Benchmark methodology

This page covers what the harnesses compute, how a delta is judged against noise, when
two numbers compare, and where the numbers are biased. The rules live in code:
`bench/_gate.py` (shared gate), `bench/bootstrap.py`, `bench/judge_calibration.py`,
`bench/bench_namespaces.py` and `bench/failure_taxonomy.py`
([source entry points](#source-entry-points)).

## Recall and answer accuracy are separate axes

**Recall@K** asks whether a relevant memory landed in the top K. **Answer accuracy** asks
whether the synthesized answer is correct. One can saturate while the other stays low.
`longmemeval.py` prints recall@K and judged accuracy as separate metrics;
`coding_agent_qa.py` prints R@5 / R@10 / MRR apart from judged QA accuracy. A headline
from an embedder with no reader and no judge is a recall figure. Do not set it beside an
accuracy number.

## Task categories

Each harness keeps its source's category labels, so a result reads per category.

| Harness               | Categories                                                                                                                                                      |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `locomo_qa.py`        | 1 multi-hop, 2 temporal, 3 open-domain, 4 single-hop, 5 adversarial. `overall_comparable` covers 1–4 (the published column); `overall_all` scores 5 as abstain. |
| `longmemeval.py`      | The dataset's `question_type` (`--question-type`); `--stale-check` labels wrong knowledge-update answers that returned the superseded value.                    |
| `memoryagentbench.py` | Accurate retrieval, test-time learning, long-range understanding, conflict resolution.                                                                          |
| `beam.py`             | Ten memory abilities, graded with the dataset's rubric judge; event ordering adds Kendall τ_b × F1.                                                             |
| `membench.py`         | Participation and observation scenarios at factual and reflective levels.                                                                                       |
| `code_intel_qa.py`    | Row `type`: `symbol_def`, `callers`, `conceptual`, `hub`, `history`, `test_set`, `abstain_probe`; plus `lane` and `facets`.                                     |
| `coding_agent_qa.py`  | Bug-fix landing, infra fix, refactor location, flaky test, perf leak, schema migration, multi-session causal, temporal, team convention.                        |
| `op_planning.py`      | Each task's `class`: `instruction_type` × `structure`.                                                                                                          |
| `pi_llm.py`           | `--kinds`: `current`, `current_2hop`, `asof`, `asof_2hop`. One fact or two, asked today or as of an earlier update's day; reported per update depth.            |

## Ground truth

| Kind                            | Where                                                                                                | How it is built                                                                                                                                                                                                              | Weakness                                                                         |
| ------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Substring gold keys             | `bench/datasets/synthetic_memory_qa.json`, `extraction_regressions.json`, `graph_regressions.json`   | Hand-written; a hit is any gold string in the returned `memory_key` or excerpt (case-folded, `_` as space)                                                                                                                   | Lenient on purpose; a verbose excerpt can match by accident                      |
| Published gold answers          | Third-party datasets ([datasets](./running.md#datasets))                                             | The dataset's answer and evidence labels                                                                                                                                                                                     | Inherits the dataset's label errors and saturation                               |
| Hand-labelled query → key pairs | `retrieval_recall.py`, `plane_ablation.py`, `hard_distractors.py` `--dataset`                        | A consumer labels queries against an existing corpus                                                                                                                                                                         | Small sets; labels stay out of the repository                                    |
| Committed query → key pairs     | `bench/fixtures/served_status/` (`queries.json`, `replay_only.json`)                                 | Synthetic corpus and queries written together; gold is the row a default read serves                                                                                                                                         | Small and invented: holds a change to main, never an absolute                    |
| Labelled by use                 | `relied_on_set.py` → `bench/datasets/relied_on/`                                                     | A search whose returned keys an agent later relied on (`used` / `used_cited` events) inside a short window                                                                                                                   | Joined by time, not id; favours what the current ranking already surfaced        |
| Documents labelled by use       | `relied_on_set.py --kind document` → `bench/datasets/relied_on_documents/`                           | A run's served documents (its read receipts) that it credited by a checked citation (a verified quote, a found citation check, a person's `correct` or `partly_correct` label); the question comes from the caller's run log | Only runs whose questions were logged; favours what the current ranking surfaced |
| Mined from merged PRs           | `bench/fixtures/code_intel_mined_*.jsonl`, `code_intel_history.jsonl`, `code_plane_ablation.py mine` | Query = issue or PR title; gold = changed `src/` files. Rows whose text names a gold path stem are dropped, and the share reported                                                                                           | The index contains every fix: absolutes are an upper bound, read paired deltas   |
| Model-authored, model-verified  | `bench/fixtures/code_intel_oss.jsonl`                                                                | A third-party corpus whose queries and paths a model wrote and a model judge checked                                                                                                                                         | A miss may be the label's; `secondary` paths are never credited                  |
| Labelled links                  | `bench/fixtures/link_quality/`                                                                       | Synthetic items with decoys, one label per link their text states ([method](#link-extraction-quality))                                                                                                                       | Small and invented: compares an extractor change with main's numbers only        |
| Quote-position decision gold    | `bench/datasets/decision_strata/`                                                                    | Synthetic items and their decisions written together; a gold decision is spans of its item, counted only once a person verifies it                                                                                           | Invented text; an origin scores nothing until people verify its rows             |

Structural code gold (`symbol_def`, `callers`) is exact but was written from knowledge of
the upstream repository. After every fresh backfill, run once without gates, read the
mismatches and correct the gold: a wrong gold is a corpus bug.

Judge calibration builds its own probes (`build_probes`): an item's gold phrased as a
reader answers is a known-correct probe; another item's gold from the same category is a
known-wrong probe. Adversarial items are excluded.

### Gold a person wrote or verified

A judged gate grades against gold a person wrote, or a model drafted and a person
checked. An item that carries its own gold, as `bench/read_surface.py`'s items do, holds
it as `gold`: `{provenance, by, answer?, nuggets?, evidence[], no_answer}`. `provenance`
is `person_written` or `person_verified`, `by` is a pseudonymous key and never a name, and
each evidence entry names its namespace, its source and an excerpt.
`require_people_gold` (`bench/_gate.py`) refuses an item whose provenance is missing or
anything else, an item with no evidence, and an item with neither answer nor nuggets,
unless the item has no answer by design. The identifier stratum is scored against its
identifiers, not by a judge, and is not checked. A read-surface plan records the
provenance as `judge.gold`, which is `null` when no judged item carries gold: no person
checked any, so its answer-quality verdicts read `advisory`.

A harness whose gold has no record per item, as a dataset's or a committed fixture's,
declares its provenance in the module constant `GOLD`:

| Gold                   | Harness                                     | `GOLD`            | How it was built                                                           |
| ---------------------- | ------------------------------------------- | ----------------- | -------------------------------------------------------------------------- |
| LoCoMo                 | `locomo_qa.py`                              | `person_written`  | People wrote the question and answer annotations                           |
| LongMemEval            | `longmemeval.py`, read by `raw_sessions.py` | `person_verified` | Questions and answers drafted with a model's help and checked by people    |
| BEAM                   | `beam.py`, read by `raw_sessions.py`        | `person_verified` | Probing questions and rubrics generated by a model and validated by people |
| Vocabulary delivery    | `vocabulary_delivery --agent`               | `person_written`  | Terms, their notes and refs, and the questions written by hand             |
| Route replay questions | `route_replay.py`                           | none              | A model writes each question from a sampled memory, its reference          |

A harness with no `GOLD` refuses `--gate` before it spends anything, and its verdicts read
[`advisory`](#the-judges-trust); its run health and its report still print.

## Judges

The reader and judge are part of the instrument, not the system under test.

- **Pinned per harness.** `longmemeval.py` and `coding_agent_qa.py` read with
  `gpt-4o-mini` and judge with `gpt-4o-2024-08-06` (the LongMemEval judge snapshot).
  `locomo_qa.py` reads with `gpt-4.1-mini` and judges with `gpt-4.1`.
  `BENCH_READER_MODEL` / `BENCH_JUDGE_MODEL` override them and print a comparability
  warning; `OPENAI_BASE_URL` points at a compatible gateway.
- **Grading Loom's answer.** `longmemeval.py --answerer loom-ask` and
  `locomo_qa.py --reader ask` grade `memory.ask`; `--ask-arms` compares `memory.ask`
  configurations on one ingest.
- **Rubrics are files.** `bench/rubrics/entailment.md` is the NLI prompt
  `dialogue_consistency.py` loads. `beam.py` uses the dataset's rubric judge.
- **Agreement.** `locomo_qa.py --second-judge-model` re-grades a sample and reports
  agreement and Cohen's kappa.

Lexical scores exist only to sit beside published lexical tables.
`longmemeval.py --lexical-scores` adds token F1, BLEU-1 and ROUGE-L on a **simplified**
answer (`--simplify-model`, default the judge; else a labelled heuristic). Without
simplification they grade verbosity: a wrong date can outscore a correct sentence
([reference values](./results.md#lexical-scoring-reference-values)). They never replace
the judge.

### Judge fingerprints

Every judge carries a fingerprint, `jf1:` and 32 hex characters, over its inputs: its
pinned models in tier order, its prompt text, its rubric files, its request budgets, the
functions that build its prompt, send its request and read its reply (the shared request
of `bench/judges.py`, with its temperature and JSON mode, included), and the other
constants those functions read. A function counts by its own logic tokens, so a comment
or a docstring leaves the fingerprint alone while an inline `max_tokens` or label word
moves it; a function it calls counts only when it is registered too. Two judged scores
compare only under one fingerprint.

`bench/judge_configs.py` registers each harness that grades with a model, and the
server's online answer judge: its prompt, its rubric sections, its user-message template
with the bounds on the question and the excerpts, its scoring table with the rule that
reads a reply, its model and its two budgets (`answer_judge_max_input_tokens` and the
`answer_judge` entry of the output budgets). That judge's model is a setting, so its pin
holds the placeholder model `-` and the catalogue's default budgets. A judge configured by
a spec file each run names, such as the [claim verifier](#claim-verifier), takes its
models, prompt and rubric files and budgets from the spec, and its `SPEC_JUDGES` entry
names its code and constants as a registered judge's entry does; its pin is the example
spec's.
`bench/fixtures/judge_fingerprints.json` pins every fingerprint, and
`tests/unit/test_judge_fingerprints.py` fails when an input changes without a new pin:

```bash
PYTHONPATH=$PWD .venv/bin/python bench/judge_configs.py --check   # the default
PYTHONPATH=$PWD .venv/bin/python bench/judge_configs.py --write   # after an intended change
```

The registry reads named inputs, each a module-level object or a method
(`Class.method`) of the harness or, written `package.module:name`, of another module, so a
harness keeps them where it can find them:

- prompt text in module constants or files, and a rubric file's bytes as the judge reads
  them (the formatter skips `bench/rubrics/` and the online judge's Markdown);
- budgets in int module constants;
- the other constants its functions read, such as a label set or a reply pattern, as JSON
  values, sets or compiled regexes. The test fails when a registered function reads a
  non-text module constant its entry does not name;
- the pinned judge model in a literal constant. An environment override such as
  `BENCH_JUDGE_MODEL` changes the run's model, never the pin. A judge whose model is
  chosen per run pins none, and its run's fingerprint adds the model it ran.

The same test scans every module under `bench/`, subpackages included, for a module-level
name like a judge's or a `--judge` / `--judge-model` option. Each module it finds is
registered or listed in `NOT_A_JUDGE` with the reason it has no judge of its own. In a
module an entry only reads a helper from, each such name must be named by an entry or
listed in `NOT_A_JUDGE` as `package.module:name`, so a new judge cannot go unpinned.

Results compare only under one fingerprint. `locomo_qa.py` writes its judge's fingerprint,
with the run's judge model, on every row as `judge`, and `--compare` refuses two files
whose rows name different fingerprints, or a row that names none, with exit 2 before any
comparison (`require_one_fingerprint`, `rows_fingerprint`).

### Judge trust

A fingerprint says which judge graded; a trust snapshot says how well it grades.
`bench/judge_calibration.py --mode snapshot` measures one fingerprint against people's
labels ([judge calibration](#judge-calibration)) and writes the snapshot
(`server/observability/judge_trust.py`):

| Figure                                     | What it counts                                                                                   |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| `labels`, `labels_by_cohort`               | Answers with a people majority and a usable judgment, overall and per cohort                     |
| `agreement`, `agreement_lower`             | The judge's label equals the people majority, over answers it decided; Wilson 95% lower bound    |
| `wrong_recall`, `wrong_recall_lower`       | Of the answers people called wrong, the share the judge called wrong                             |
| `undecided_rate`                           | Labelled answers the judge left undecided                                                        |
| `self_agreement`                           | Answers whose repeat labels all agree                                                            |
| `tpr`, `fpr`, `youden_j`, `n_pos`, `n_neg` | The judge's rates against people, and J = TPR − FPR                                              |
| `cost_ratio`, `judge_usd_per_item`         | What judging cost against its budget, and per answer                                             |
| `broken`                                   | Labelled answers the judge could not judge, left out of every rate                               |
| `alpha`                                    | The risk level an abstaining judge's thresholds were chosen at; null for one that never abstains |
| `coverage`, `coverage_by_tier`             | The share of operative claims some tier decided, and each tier's share                           |
| `grounding_agreement`                      | Of the claims the grounding checker supported, the share the verifier also verified              |
| `grounding_human_agreement`                | Of the answers the checker alone verified, the share people called correct                       |

A gate that reads a snapshot of its own judge's fingerprint takes the snapshot's TPR and
FPR as its [calibration](#judge-calibration), so the Δ/J correction and the J the trust
line prints are one figure; `--trust-snapshot` and `--judge-calibration` do not go
together. A snapshot whose `youden_j` is not its TPR − FPR to the 4 places rates are
stored to, whose `labels` is not the sum of its cohort counts, or that names a cohort or
tier twice or lists its tiers out of order is refused. The figures a snapshot must reach
are gate configuration: `--trust-thresholds <json>` on a harness that takes the gate
flags, `gate.trust_thresholds` in a `read_surface.py` plan. A field left out keeps its
default:

| Threshold         | Default | Reads                                                                     |
| ----------------- | ------- | ------------------------------------------------------------------------- |
| `min_labels`      | 100     | `labels`, at least                                                        |
| `min_per_cohort`  | 20      | each main cohort's labels, at least: `cohorts`, else every cohort present |
| `agreement_lower` | 0.8     | `agreement_lower`, at least                                               |
| `wrong_recall`    | 0.8     | `wrong_recall`, at least                                                  |
| `undecided_max`   | 0.10    | `undecided_rate`, at most                                                 |
| `self_agreement`  | 0.9     | `self_agreement`, at least                                                |
| `min_j`           | 0.6     | `youden_j`, at least                                                      |

A judge model that also answers in a compared arm grades its own work: the judge is
circular. Each judged harness checks its judge models against the answering models of
the two arms each comparison reads, by model family: the id without a provider prefix
(`openai/`) or a date suffix (`-20251001`, `-2024-08-06`). `locomo_qa.py` reads the
files' reader models, `longmemeval.py --ask-arms` each arm's reader model, and
`route_replay.py` each arm's tiers. The check reads only the models a run names as
answerers: `memory.ask` answers with the server's model and a server-side reranker ranks
with its own, and the run names neither, so neither is checked.

`raw_sessions.py` uses one `--model` as the agent and the judge, so every comparison it
records reads `advisory`, and `python -m bench.raw_sessions decide` reads no advisory
verdict: a decision row that needs one reads not decidable and names the trust state. Two
readings use the advisory `lme` gate's statistics instead, because the same judge would
grade BEAM: `stage-check` skips BEAM when the gate's upper bound is below its margin and
both is not clearly best, and its line says it read an advisory gate's statistics and
why the gate is advisory; `decide` reads the same skip, so a row that needs a BEAM
record names `BEAM skipped` and asks for none. Neither reading is a verdict.

### Claim verifier

`bench/claim_verifier.py` judges an answer claim by claim, and backs every decision with an
excerpt of a Loom result the judge read. A judge that reads only the answer and a gold
sentence grades how the answer sounds; this one checks each claim against the documents.

An extraction model splits the answer into **operative** claims, the ones that answer the
question, and **supporting** claims, each with the words of the answer that make it. A
claim whose words are not in the answer is dropped and counted (`dropped_quotes`); claims
past the spec's `claims.operative_max` and `claims.supporting_max` are cut, in answer
order, and counted (`cut_claims`). A claim is an assertion, or an absence: that something
does not exist, did not happen or is not recorded.

A verifier model then decides each claim. It reads the item's question and the claim,
never the answer, its arm or its id, so it cannot favour an arm, and an equal claim of two
arms is decided once per repeat by one run. It reads with `loom_search`, `loom_fetch` and
`loom_query` from the `?toolset=context` listing, and nothing else: a call to another tool,
to an op that is not read-only, or with SQL text in its arguments is refused before
anything is sent, and counted by kind (`refused`: `tool`, `write`, `sql`). The run's token
must be a viewer token whose reach is exactly the spec's `reach`: what it claims and every
namespace the server lets it read (`namespace.list_accessible`), its subject's grants
included, at viewer in each. A repository the org lets every member read stays readable
under any token of the org, so the reach does not leave it out.

Each decision is checked against the text of the tool results the run read, after the
result cut. An excerpt counts when, with each run of whitespace made one space, it is in a
result, as written or with its JSON string escapes decoded. An error result counts as
unread. A result may echo what its call sent, as `loom_query` answers each call's `op` as it
was sent, so an excerpt that the call's own arguments hold is not read from its result. A
search's words are the exception: a search looks for them and does not write them back, so
a passage that holds them was read, and only a string of the result that is the search's
words whole is taken for their echo. The rubric tells the verifier so.

| Decision       | Reason                     | When                                                                                                 |
| -------------- | -------------------------- | ---------------------------------------------------------------------------------------------------- |
| `verified`     | `supported`                | every excerpt it cites was read; an absence also needs a complete search                             |
| `refuted`      | `contradicted`             | every excerpt it cites was read, and one holds the `corrected_value`                                 |
| `unverifiable` | `no_evidence`              | the verifier found nothing either way                                                                |
| `unverifiable` | `citation_missing`         | a verification cites no excerpt                                                                      |
| `unverifiable` | `citation_not_read`        | an excerpt is in no result the run read                                                              |
| `unverifiable` | `refutation_without_value` | a refutation names no `corrected_value`                                                              |
| `unverifiable` | `refutation_unsupported`   | no cited excerpt holds the `corrected_value`                                                         |
| `unverifiable` | `absence_not_exhaustive`   | an absence with no `loom_search` of the run whose coverage reads `complete`                          |
| `error`        | `judge_failure`            | a model request failed, the run read nothing and a call failed in Loom, or a reply could not be read |
| `error`        | `budget_cut`               | the run's tool calls or turns ran out before a decision, or the item or run budget did               |

An answer is `ERROR` when any decision errored. Over its operative claims it is then
`WRONG` when one is refuted, `UNDECIDED` when one is [undecided](#abstention), `WRONG`
when one is unverifiable, and `CORRECT` when all are verified. Supporting claims never
move the label, and refuted ones are counted (`supporting_refuted`). An answer that
declines to answer is `CORRECT` on an item whose gold has `no_answer` and `WRONG` on any
other. Repeats combine by the [majority label](#repeats-and-the-majority-label), and the
gate counts an `ERROR` answer as a broken run of its arm ([run health](#run-health)),
never as wrong. Given the read-surface run folder the answers came from
(`gate --from-run`), the gate counts a trial of that run that broke before an answer the
same way.

The judge spec (`bench/fixtures/judge_trust/judge_spec.json` is the example) holds the
models, the budgets, the tiers of the [cascade](#the-cascade) and the digest of the three
tools' definitions. Each claim's run has
`tool_calls_per_claim`, `model_turns`, `max_tokens` and `result_chars`; each answer and
repeat reserves `cost_micro_usd_per_item` of the run's `--max-spend-usd` before it starts.
A run past its tool calls or turns is made to answer, and a reply with no decision is a
`budget_cut` (`loop_limit`); an answer past its budget sends no more claims
(`item_budget`); an answer the cap cannot reserve is not judged (`spend_cap`). A model
request is sent again after a 429, a 5xx or a transport error, as the tool loop's are; one
that still fails, or that the API refuses, is a `judge_failure` of its claim alone, and
the turns paid before it count against the cap. A run whose every call failed or was
refused, one of them with a transport, HTTP or JSON-RPC error, is a `judge_failure`
(`loom_unavailable`), never an unverifiable claim. The budget is checked before each claim
and not within a claim's cascade, because one cascade serves every answer to the item that
makes the claim in that repeat. An answer can therefore pass its budget by one claim's
whole cascade: the tool loop, up to `decision_repeats − 1` more verifier decisions and
`decision_repeats` second-family decisions, each carrying every result the loop read. A
run's spend can pass `--max-spend-usd` by that much for each answer in flight
(`--concurrency`), and the preflight's high estimate, one budget per answer and repeat,
does not count it.

The fingerprint covers the models in tier order, the prompt files under
`bench/rubrics/claim_verifier/`, the rubric, every budget and `decision_repeats`, the
scoring file (its risk level, thresholds, checker windows and held-out half, the defaults
of what it leaves out included) with the reply schemas, the tools' digest, and the identity
the grounding checker reports. It also covers the code and constants the `claim_verifier`
entry of `SPEC_JUDGES` in `bench/judge_configs.py` names: every function from filling the
prompts and sending the requests (`bench/judges.py`'s request and the tool loop's, with
the text a call past the tool budget gets) to reading the replies, running the cascade and
labelling the answer. Those include the cut of a tool result, whose text is what an excerpt
is checked against; the effort, the retry counts, the refusal rules and the patterns they
read; and the grounding checker's calls, with the page limit of a gold document read, the
checker's timeout and the word pattern that picks a citation. The spec's `reach`, the two
families `second_family` declares (only the preflight reads them) and where the files sit
do not count. `bench/fixtures/judge_fingerprints.json` pins the
example spec's fingerprint as `claim_verifier`; a run writes its own on every row.

The gate prints each arm's mean answer length and cost, the judge's spend, its errors by
reason, the verifier's refusals and the cascade's coverage beside the verdict. None of them
is scored.

The gate clusters by item, so over fewer than 50 items its verdict reads the
[few-cluster rule](#few-clusters). `gate --by cohort` also gates each cohort of the items
it compares, the measured-goal report's rule for its cohorts: a cohort of at least 30 items
(`min_units`) gets its own verdict, and a smaller one prints its intervals as reported,
never a verdict, since an interval over so few items is too wide to decide on.
The pooled comparison is the one the run was planned for, so its verdict alone sets the
exit code; a cohort's verdict says where a pooled result comes from.

#### The cascade

A claim goes through up to three tiers, and the first that decides it stands:

1. The **grounding checker**, when the spec names one (`grounding_checker`), for an
   assertion: it scores the claim against passages of the item's gold evidence.
2. The **verifier**: the tool loop above, then more decisions over what it read.
3. The **second family**, when the spec names one (`second_family`): a model of another
   family deciding over the same results.

A claim no tier decided is `undecided` (`abstained`). An error in any tier ends the
cascade, and the claim errs unless a tier before it already decided the claim, which can
happen only on the [runs that measure the judge](#abstention): that decision stands.

The grounding checker is the operator's local endpoint, run as a service beside the run:

```text
POST <url>  {"pairs": [{"id": "w0", "claim": "...", "passage": "..."}, ...]}
200         {"checker": "<identity>", "scores": [{"id": "w0", "support": 0.93}, ...]}
```

The spec names only the identity the checker reports, such as `checker:example@1`, never a
model: the operator's endpoint names its checker, and the fingerprint covers that
identity. The preflight asks it with `{"pairs": []}` and refuses a run whose checker
reports another identity, cannot be read, or has no URL. It also refuses an item whose
gold evidence the checker could not read or cite: evidence that is not a list of objects,
each with a `namespace`, a `source_uri` of at most 256 characters and, when it names one,
a `revision` from 1. The run reads each gold evidence document with `loom_fetch` under the
verifier's token, a page at a time as the server's reply budget cuts it, following each
page's `cut.next` for at most 8 pages; the text past them is not scored, and a page of a
document changed since the first ends the read. It sends the text in windows of the
scoring file's `checker.window_chars` characters overlapping by `checker.window_overlap`,
at most `checker.batch_pairs` pairs a request. A support at or above `checker.support_min`
verifies the claim, citing the slice of the best window that holds the most of the claim's
words. The checker never refutes and never decides an absence: a support below the bar
sends the claim on to the verifier, and so does a checker that fails (an HTTP error, a
timeout, an answer that is not JSON, an answer that names another checker than the spec's,
a missing id, a support outside 0 to 1). Each row counts its claims whose checker failed
(`checker_failed`), and `run.json` counts each failure once, though answers with an equal
claim share it. Its requests carry claim text and gold passages, so it runs where the
corpus may be read.

The verifier tier takes the tool loop's decision and `decision_repeats − 1` more (3 in all
by default), each over the results the loop read and checked against them as the loop's
own is. The decisions run at temperature 0, and one prompt asked again gives one answer
again, so each reads the results in another order, shuffled by a seed of the item and the
claim: a re-run asks the same prompts. A run that read too few results for that many
orders (one result has one order, two have two) asks each order once and counts its
decision for every repeat that comes back to it. Such a confidence carries less
information: over one result the second family always reads 1, and the verifier 1 or 2/3.
The tier's decision is the outcome most decisions reached, and its confidence the share
that reached it; a tie has confidence 0 and keeps `refuted`, else `unverifiable`. The
second family makes `decision_repeats` decisions over the same results and is read the
same way. Its `family` and `verifier_family` are declared, and the preflight refuses a
spec where they are equal or where both model names run on one provider: a declared family
cannot hide one provider.

#### Abstention

The scoring file's `abstain_thresholds` holds a threshold per tier (`verifier`,
`second_family`): a tier left out never abstains, one set to null decides nothing, and one
set to a value from 0.5 to 1 decides a claim at or above that confidence and passes it on
below. Thresholds come with the risk level `alpha` they were chosen at and the held-out
half (`holdout`) that did not choose them, and the scoring file refuses thresholds without
both. `judge_calibration.py --mode thresholds` chooses them on labelled answers
([judge calibration](#judge-calibration)). The bound it gives is per tier, over answers
like the ones it read: with probability at least 1 − `delta`, an answer whose every
operative claim the tier decided at or above its threshold gets a label from that tier
that disagrees with people at a rate of at most `alpha`. It does not bound the cascade as
it runs. There a tier decides only the claims the tiers before it passed on, a harder set
than the one its threshold was tested on, and the claims of one answer can be decided by
different tiers, a label neither tier's test covers. The held-out snapshot measures the
cascade as it runs.

Each judgments row counts its operative claims by the tier that decided them (`tiers`).
**Coverage** is the share some tier decided: `run` prints it with each tier's share, and
the gate prints it per arm. An answer whose majority label is `UNDECIDED` leaves the
comparison and counts against the [undecided cap](#run-health), which reads final labels
after the whole cascade, never a tier's abstention.

Two kinds of run measure the judge itself:

- `--full-cascade` also runs the verifier on each claim the checker supported, keeping the
  checker's decision. Each such claim records the verifier's (`verifier`), and the row
  counts the claims both decided and those both verified (`grounding`).
- `--record-confidence` judges the answers outside the held-out half (below), runs every
  tier on every claim and records each tier's decision and confidence (`tier_outcomes`).
  Its rows carry no verdict: the gate refuses them, and `--mode thresholds` reads them.

Thresholds are chosen on one part of the labelled answers and trust is measured on the
rest. The scoring file's `holdout` names the split: an answer is held out when the first 8
bytes of sha256(`<seed>:<answer_id>`), as a share of 2⁶⁴, fall below `share`. It is set
before the confidence run, which refuses a scoring file without it and judges only the
answers outside it; `--mode thresholds` chooses on those, `run --held-out` judges only the
held-out ones, and `--mode snapshot` reads only those. Each labelled answer is judged
once, and measuring trust on the answers that chose the thresholds, which would inflate
agreement, cannot happen.

A snapshot of a judge with a grounding checker holds two agreement figures, read from a
`--full-cascade` run: `grounding_agreement`, the checker against the verifier on the
claims the checker supported, and `grounding_human_agreement`, people against the checker
on the answers it alone verified.

## Metrics

| Metric                     | Definition                                                                                                                                                  | Computed in                                      |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| recall@K                   | Share of questions with a gold hit in the top K                                                                                                             | `quality.py` `summarise`, `retrieval_recall.py`  |
| MRR                        | Mean of 1 / rank of the first gold hit (0 when none)                                                                                                        | same                                             |
| rank@1                     | Share of questions whose gold ranked first                                                                                                                  | same                                             |
| precision@K                | Gold hits among returned hits, averaged                                                                                                                     | `quality.py`                                     |
| `best_cos_rank`            | Rank of the highest-cosine hit; a gap from rank 1 means fusion put a weaker match first                                                                     | `retrieval_recall.py`                            |
| exact@1, caller-set F1     | Structural code exactness                                                                                                                                   | `code_intel_qa.py`                               |
| abstain precision / recall | Recall = probes abstained on / probes; precision = probes abstained on / all abstains                                                                       | `code_intel_qa.py`                               |
| `placebo@k`                | Per question, as many paths drawn (seeded) from the pool the system returned across all conceptual questions. Recall below it is pool coverage, not ranking | `code_intel_qa.py`                               |
| tokens per answer          | Mean / p90 `tokens_returned` per answered question                                                                                                          | `code_intel_qa.py`, acceptance benches           |
| judged accuracy            | Majority label CORRECT over repeats                                                                                                                         | `_gate.py`                                       |
| flip rate, discordance     | Within-arm share of repeated items whose labels disagreed; between-arm share of pairs whose majority labels differ                                          | `_gate.py` `flip_rate`, `GateResult.discordance` |
| failure stage              | `extraction`, `graph_resolution`, `retrieval_ranking`, `compression_loss`, `reader`, `not_verbatim`                                                         | `failure_taxonomy.py`                            |

The failure stage is computed per missed item, in pipeline order: not recalled is
`retrieval_ranking`; gold in a retrieved excerpt but answered wrong is `reader`; gold only
in the raw evidence behind a retrieved memory is `compression_loss`; gold nowhere
verbatim is `not_verbatim`. `lme_diagnose.py` dumps LongMemEval misses with these labels.
A `reader` regression under unchanged retrieval is the reader's.

Request failures are excluded from ratios, never counted as misses (`code_intel_qa.py`
prints `errors(excluded)`). `quality.py` aborts on any HTTP failure.

### Noise tiers

`memory_degradation.py` asks the same prompts for the same facts at every tier and adds
only noise. For `G` facts and a noise share `r` of the namespace's rows, a tier holds
`round(G * r / (1 - r))` distractors:

| Noise share `r`     | 0   | 0.25 | 0.5 | 0.8 |
| ------------------- | --- | ---- | --- | --- |
| Full set, `G` = 60  | 0   | 20   | 60  | 240 |
| `--small`, `G` = 12 | 0   | 4    | 12  | 48  |

The four classes of noise take turns, so every tier above 0 holds all of them, and each
tier contains the one before. The `control` arm adds as many unrelated facts instead: a
loss there comes from the size of the namespace, not from what the noise says.

Each tier is judged against tier 0 of the same run, never against a stored number: the
fact is among the first three for at least 90 percent of the prompts it was with no noise,
and at most 2 percent of the prompts show another repository's rule in the plugin's hook.
One prompt of the small set is 8 percent, so there one prompt may be lost and no such rule
shown. A run is not valid and prints no score when its rows do not read back with the labels
they were written with, when the hook's pack lacks its memories because its deadline cut
them or their search failed, or when a read finds less than 80 percent of the facts at
tier 0. Answers for which the server fell back on something are scored, and the table
counts them as `degraded`.

**Notes that a replaced decision made outdated.** The set also holds 12 decisions that were
replaced (4 with `--small`), each with a prompt and five notes that name what its old text was
about. No note is linked to the decision:

| Note          | What it is                                  | The mark              |
| ------------- | ------------------------------------------- | --------------------- |
| `outdated`    | falls with the old text                     | has to be there       |
| `newer`       | written after the replacement               | must not be there     |
| `confirmed`   | `memory.verify` came after the replacement  | must not be there     |
| `past`        | says itself that the thing was replaced     | must not be there     |
| `still_right` | as old as `outdated`, and true all the same | printed, with no gate |

In one namespace the new text takes the decision's key. In a second one it stands under a key of
its own beside the old text, so nothing was replaced there. Both are filled before the first read.
For `memory.search` (its first ten hits) and for the plugin's hook, at least 90 percent of the
`outdated` notes that are shown carry the mark, no `newer`, `confirmed` or `past` note does, no
note of the second namespace does, and for every prompt the notes that both namespaces show come
in one order: a mark moves no note. What a mark is worth on a note such as `still_right` is
measured on a labelled set by [`names_replaced.py`](./running.md#names-a-replaced-decision-was-about).
The run is not valid when a row of these namespaces is not served, or when the server has not listed
the replacements within 90 seconds. It is not valid either when a read shows fewer than three
`outdated` notes for four prompts in one of the namespaces, shows no `newer`, no `confirmed` or no
`past` note, or has no prompt with two notes that both namespaces show, whose order can be compared.
`degraded` counts the answers for which the server fell back on something: it leaves out a mark that
it had no time to confirm. On a server that makes no such marks this part prints `not run`, and the
tiers are scored as they are.

### Per query kind

An overall recall or MRR can hide a kind of question that got worse under one that got
better. A question of a `retrieval_recall.py` or `relied_on_sweep.py` dataset may name
its `kind`:

| Kind         | The question                                                               |
| ------------ | -------------------------------------------------------------------------- |
| `identifier` | names an exact identifier: an error code, a ticket key, a symbol, a header |
| `paraphrase` | asks in other words than the stored text's                                 |
| `freshness`  | needs the current value of something that changed                          |
| `multi_hop`  | needs two or more items, the later ones found through the first            |

A question's kind is set when the question is written, from what it asks and never from
how Loom answered it. A question without one reads `unlabelled`, and a kind outside the
four refuses the run. `retrieval_recall.py` prints recall@k, MRR and rank@1 per kind
after the overall figures, writes the kind into its CSV and its run payload (`by_kind`),
and `--min-recall-kind identifier=1.0` fails a run whose identifier recall is under the
floor or that scored no identifier question.

`relied_on_sweep.py` compares each kind with at least `--min-kind-n` questions (30) on
its own [paired bootstrap](#paired-clustered-bootstrap), and `--min-lb` gates the MRR
lower bound of each such kind beside the overall one. A kind with fewer questions is
reported and not gated, and kinds are never merged to reach the minimum. A ranking
weight or multiplier moves only when the overall lower bound and the lower bound of
every gated kind clear the threshold.

### Trace decomposition

`trace_decompose.py` measures what an agent spends to find what it reads, from the
OpenTelemetry GenAI spans the agent exports, with no server and no credential. A cohort
file assigns each question to a cohort by a span attribute, a pattern over the question's
first user message, or both, and every measure is reported per cohort
([guide](../guides/measure-agent-read-cost.md)). A generation call is a span whose
operation is `chat`, `text_completion` or `generate_content`, or one that names no
operation and carries usage. An `embeddings` or `invoke_agent` span carries usage too,
and counting it would add a call, or the run's whole usage, a second time.

**Decision questions.** A rule's `question_pattern` is matched, ignoring case, against the
first user message of the question's first generation call: its `gen_ai.input.messages`,
else its `gen_ai.user.message` events. A rule with `text_attribute` reads that span
attribute instead, from the question's earliest span that carries it, of any kind. The
text is read while the span is parsed, and only whether each rule matched is kept. A
question whose first generation call has no user message, or none of whose spans carries
the rule's `text_attribute`, never matches a pattern. The shipped pattern
(`DECISION_QUESTION_PATTERN` in `bench/trace_decompose.py`) finds questions about what
was decided, who owns or decided something, and when or how it changed. The example
cohort file `bench/fixtures/spans/cohorts_decisions.json` puts them in the
`decision_questions` cohort, ahead of a general cohort whose rule matches the fixture's
`service.name`: a deployment's file names its own attribute there, or its other questions
are reported under `unassigned`. The measured-goal report prints that cohort as "decision
questions", and a plan that names it a goal cohort gets its cost and time verdicts.

**Tokens per question.** Each generation call's input splits, in prompt order, into tool
definitions, the system prompt, the history messages and the tool results; whatever input
they leave is the unsplit input. Output and reasoning follow. The call's usage gives its
input; a region is counted by `--count-endpoint` or estimated at UTF-8 bytes / 4. Only
region sizes are estimated, never usage. When the span carries every region's source, the
estimates scale so the regions sum to the input. When one is absent they only shrink to
fit, and the rest stays unsplit, in the place of the first absent region: first in the
prompt when the definitions are absent, else after the regions the span records.

**Cost.** Cache reads cover the prompt's first tokens, cache writes the next, and the rest
is fresh. Each region is priced at the rate of its share, at the long-context tier the
call's whole input reaches, through `token_rates_per_1k` in
`server/observability/cost_accumulator.py`, the same rates `turn_cost_usd` books. A model
the price table lacks leaves its cohort's cost unknown; the report gives the share of the
cohort's calls on it and the cost of the rest. A call without usage has no cost: the cost
covers the calls with usage, the report gives the share of calls without it, and a cohort
where no call carried usage has no cost at all, never a 0.

**The uncached-share rule.** The conventions count cached tokens inside the input token
count, and some exporters report only the uncached share. The cohort file's
`input_includes_cache` is `true`, `false` or `auto`; `auto` reads the input count as the
uncached share when the cache read and write counts together exceed it. The report states
the setting and how many calls it read each way. Reading the uncached share as the whole
input would count the cache twice.

**Calls and turns.** A call opens a turn when its input holds more user messages than the
previous call's. Without messages, it opens one when it starts more than `--turn-gap-s`
after the previous call ended.

**Time to answer and the batch rule.** Wall time is model time (the union of the
generation intervals) plus critical-path tool time plus gap. A tool span belongs to the
batch of the last generation that started at or before it, wherever it ends, and a batch
adds only its slowest call to the critical path. Wall time below model plus critical-path
time reads as overlap, with the gap 0. Tool calls per batch is the parallelism.

**Time to first evidence.** With a citation map, the time from the question's start to
the end of the first tool result that holds an id or link the answer cites, and the
tokens of the calls that ended by then. A question whose results hold none is `not_found`;
without a map, or for a question the map lacks, it is `unavailable`. When a call before
the evidence carried no usage, the question's tokens are unknown: the cohort's figures
leave it out and give how many they left out.

**Failed or retried reads.** With a query log, the failed statements by error class per
turn. The statement after a failure within `--retry-window-s` is its re-issue, with a
changed or the same shape; a shape ignores literals and whitespace. Only the rows of the
named cohort's questions count, and the rows that match none of them are reported.

**Dependent-chain share.** Of the steps (a generation and its tool batch) that call a
live-query tool, the share whose generation started after an earlier live-query result
returned: a chain that waited, rather than a parallel batch.

**Fallback rate and upstream calls.** With an integration map, per integration and week
after its cutover, the questions in its scope that still called a per-system read tool.
Read-before-write lookups count apart, and held-back questions are left out. Upstream
calls are the tool calls by class: Loom reads and writes, the consumer's own reads and
writes, and other.

**Labels.** Every figure is `exact` (provider usage or a count), `estimated` (bytes / 4)
or `unavailable` (the spans lack the attribute; the share of calls missing it is reported
beside the figure, never a silent 0). An empty definitions array is an exact 0.

**The sum check.** Per cohort, the components of the calls with usage must sum to that
usage within 0.5%. A cohort outside it exits 3 after the outputs are written, naming the
cohort and the calls whose counted regions overflow their input. A setup error exits 2.

## Baselines

Loom compares against techniques and its own arms, under the same instrument on the same
ingest.

| Baseline                                                          | Where                                                                              |
| ----------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Lexical-only, lexical plus query expansion, vector-only retrieval | `make bench-code-legs`: each a paired B arm against the hybrid default             |
| Summary-only memory                                               | `msc_dmr.py` `digest` arm beside `ask`, `search`, `search_recall`, `search_reader` |
| Store verbatim vs extract facts                                   | `memoryarena/` and `memorydata/` `verbatim` / `extract` modes                      |
| Long context, BM25, plain dense retrieval                         | `memoryarena/memory_server.py` arms                                                |
| Coding agent with the plugin off                                  | `code_plane_ablation.py` arm A                                                     |
| Bulk file reads                                                   | `code_shunt_tokens.py` "cold" arm                                                  |
| Brute-force nearest neighbours                                    | `vector_tenant_recall.py`                                                          |
| One strong or one cheap synthesis model                           | `route_replay.py` strong, cheap and cascade arms on frozen retrievals              |
| The source system's native ranking                                | `clickgap_migration_validate.py`: the export's `recall_count` order                |
| Per-plane ablation                                                | `plane_ablation.py` `execution_planes` masks                                       |

## Statistics

### Paired, clustered bootstrap

A ranking change ships on the **lower bound** of the paired delta, not the mean.
`paired_bootstrap` takes per-item deltas (B minus A), resamples whole clusters with
replacement (10,000 resamples, `seed=7`), and reads the 2.5th and 97.5th percentiles. A
gain counts only when the lower bound is above zero. Items about one mechanism move
together, so harnesses pass a cluster key: a conversation, a question type, or for code
the first two path segments (`cluster_of_path`). Too few clusters make the interval too
narrow; read `clusters` beside the bound. `code_plane_ablation.py` adds a paired Wilcoxon
signed-rank test over per-task means across seeds.

### Repeats and the majority label

The reader re-rolls even at temperature 0, and retrieval inside synthesis re-decomposes
the query. `--repeats N` asks and judges each item N times on the same retrieval and keeps
the **majority** label, the one most runs reached of CORRECT, WRONG and, from a judge that
abstains, UNDECIDED. A tie is WRONG, or UNDECIDED when UNDECIDED is in it; an item is ERROR
only when every run errored.
Gate runs use three repeats (`GATE_REPEATS`). `identical_share` over the repeats'
`top_keys` shows whether a flip was the reader's or the retrieval's. Repeats cut label
noise ([simulation](./results.md#majority-voting-on-simulated-reader-noise)); only more
items cut sampling noise.

### The verdict

Run health is checked before the paired verdict, on every comparison the gate reads
and whatever the flags. A pair of arms is in one of three states, and a harness
prints by the state:

| State      | When                                                                             | What the harness prints and writes                                                                                                                                 |
| ---------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Not judged | Judging is off, or the item has no reference to judge against                    | No accuracy comparison and no gate. Such items are outside the inventory, and their count is printed                                                               |
| Withheld   | An arm has an unfinished item, a broken share above the limit, or no usable item | The run-health lines and the reason. No accuracy of either arm in the comparison's table or record, and no delta, bound, win/tie/loss count or calibrated headline |
| Published  | Every item has a result or a failure receipt, and each arm is within the limit   | The harness's report over the items left after exclusion, beside the run-health lines with the excluded count                                                      |

`--gate` adds the statistical verdict block to a published pair.
`vocabulary_delivery --agent` prints its verdict on every run, as the block for
a published pair and as the reason for a withheld one, and takes no `--gate`,
because the verdict sets the exit code. The gate's record is part of
the report a harness writes, with or without the flag, in every harness but the
two below. A withheld record holds the health counts and reasons and no numeric
comparison field.

Two harnesses print a report of one run beside the comparison, in every state.
`pi_llm.py` prints its table per depth, arm and kind as each round of a depth
finishes, before the gates run: each kind's rates over the questions that were
answered, with the failed ones counted in `errs`, and its accuracy over the
planned questions as `acc_planned`. It runs its gates, and records them, only under
`--gate`. `longmemeval.py --ask-arms` prints the by-type tables and the overall
lines of its first arm, and under `--top-k-sweep` a table per k over every arm.
They count an item that raised or a failed judge call as WRONG, as a run with
one arm does, and the harness writes the gate's record to no file.

A run can make more than one comparison, and then exactly one of them gates.
The gating comparison is fixed in the harness and named before the run's first
write, so no result chooses it; the exit code follows its verdict alone. The
others are descriptive: a harness prints and records them, labelled as such,
and they set no exit code. `pi_llm.py --gate` asks every question in two arms
on one ingest, right after the last write and again once the store has settled
([corrections and time](./running.md#corrections-and-time)), and makes three
comparisons:

| Comparison                                                   | Role        |
| ------------------------------------------------------------ | ----------- |
| Two-fact minus one-fact questions, in the settled arm        | Gating      |
| Two-fact minus one-fact questions, in the at-once arm        | Descriptive |
| The settled arm minus the at-once arm, on the same questions | Descriptive |

The third has no threshold and no verdict: it reports the delta and its
interval. A row of the settled arm records whether a read found the store
settled before it was asked, and the gating comparison is over all the arm's
rows, settled or not: leaving out the namespaces that did not settle would
select the episodes by their outcome.

#### Run health

The inventory is the `expected` keys a harness passes, every key of either arm
and every key with a failure receipt. In each arm an item is one of:

- **Unfinished**: no label and no receipt, so nothing says the item ran. One
  unfinished item withholds the comparison at any limit.
- **Broken**: a failure receipt from the harness, with or without a label, or
  labels that all errored. The receipt says the item ran and why it has no
  usable result.
- **Usable**: at least one judged label. One judged repeat outvotes errored
  repeats. Label disagreement is a repeat-stability reading, not a broken run,
  and a wrong answer or an abstention is not a failure receipt.
- **Undecided**: a majority label of UNDECIDED, from a judge that
  [abstains](#abstention). The judge ran and did not decide: the item is neither
  broken nor paired.

A harness that knows its plan passes it as `expected`, so an item absent from
both arms is unfinished. Without a plan the inventory is the union of the two
arms' keys: an item one arm lacks is unfinished, and an item both lack is not
seen. `locomo_qa.py --compare` and `membench.py --compare` read two result files
that carry no plan, so two files that hold different questions are withheld.
`route_replay.py rejudge` reads the questions its replay saved in the results
file; for a file that saved none it reads the union of the arms' rows and prints
that the plan was not recorded.

| Harness                                | Inventory                                                                                        | Receipt of a broken run, and its reason                                                                                                                                                                                                            | Receipt of a build that wrote no memory (`zero_evidence`)                                                                                                                                                 |
| -------------------------------------- | ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `locomo_qa.py --compare`               | The union of the two files' questions                                                            | `ingest_errors` above 0 on the question's row, copied from its conversation build's `errors` (`failed_ingest`); a label of `ERROR`, from a failed search, reader or judge request (`all_repeats_errored`)                                          | `memories_written` of 0 on the question's row, copied from its conversation build's `written`. The cell is empty for a conversation with no turn to ingest                                                |
| `longmemeval.py --ask-arms`            | The union of the arms' judged rows                                                               | `judge_rationale` starting `item error:` (`item_error`); on a single-trial row, `judge_rationale` starting `judge error` (`judge_error`). A row with `repeat_labels` is read by its labels: a failed judge call among its repeats is a WRONG label | `built` on the item's first row, with `memories_written` of 0 and `build_segments` above 0. It marks every row of the question, in each arm                                                               |
| `membench.py --compare`                | The union of the two files' `qid`s                                                               | `error` on the row (`execution_error`)                                                                                                                                                                                                             | `memories_written` of 0 on a row whose `stored_chars` is above 0                                                                                                                                          |
| `pi_llm.py --gate`                     | In each arm, each (episode, depth, time) the run asks as both a one-fact and a two-fact question | `error` on the question's row: `namespace_not_registered` when the registration of its episode's namespace was not confirmed; else the `code` of the refusal that stopped it (the server's error code, or `NETWORK`); else `request_error`         | `error` on the question's row with the `code` `zero_evidence`: every write of its episode was answered with an empty `written` list. A failed write is a broken run under the receipt of the third column |
| `route_replay.py replay` and `rejudge` | The replayed questions that have a reference                                                     | `search.abstain_code = capture_error` on the frozen question, in both arms (`capture_error`); a verdict of `error`, from a failed ask or judge call (`all_repeats_errored`)                                                                        | None: it ingests nothing                                                                                                                                                                                  |
| `relied_on_sweep.py`                   | Every question of the dataset                                                                    | `Row.error` from the search request (`request_error`)                                                                                                                                                                                              | None: it ingests nothing                                                                                                                                                                                  |
| `vocabulary_delivery --agent`          | In `off` and `on`, each question with a term; a governed one once per forced recall outcome      | `error` on the item's event in every repeat of the arm, from a failed free-tier request or session start (`request_error`); a judge reply `normalize_label` reads as neither CORRECT nor WRONG in every answered repeat (`all_repeats_errored`)    | None: the fixture's memories are written with `memory.set` before the first question, and a failed write stops the run                                                                                    |

An item is a broken run with the reason `zero_evidence` when the run built its
namespace, its history had something to ingest, and the build wrote no memory:
the item is answered from an empty namespace. The three harnesses that build a
namespace from a dataset's history, `locomo_qa.py`, `longmemeval.py` and
`membench.py`, record it, each in the field the table names:

- The reason is recorded where the build is: on each arm of
  `longmemeval.py --ask-arms`, which share one ingest, and under `--compare` in
  the file of the run that built the namespace. The item leaves both arms'
  denominators either way.
- A row on a reused namespace (`--reuse-csv`, `--namespaces-json`,
  `--namespace-json`) is never a `zero_evidence` receipt: that run did not
  build the namespace, and the file of the run that did holds the build.
  `locomo_qa.py` and `membench.py` leave its `memories_written` empty, not 0;
  `longmemeval.py` leaves `built` empty beside a `memories_written` of 0.
- A history with nothing to ingest, no session or no turn, is not a broken
  run: it had no evidence to write.
- An item has one reason. A failed ingest or a run that raised keeps its own
  (`failed_ingest`, `item_error`, `execution_error`), whatever the count.

`pi_llm.py` builds its namespaces from the episodes it generates, one
`memory.set_from_messages` call per update, and records the receipt at the
build: an episode whose writes were each answered with an empty `written` list
is asked nothing, and each of its questions is a broken run of both arms with
the `code` `zero_evidence` in its row's `error`. An episode with one written row
is asked as any other, and a reply with no `written` field is no count.

The receipt reads what the build wrote, not what a search recalled: an arm that
recalls nothing has a wrong answer, not a broken run. The count is the rows the
build's `memory.set_from_messages` calls returned as written. A deferred call
returns none, so a build whose calls were all deferred reads as having written
no memory: no harness waits for the queue. `membench.py`'s
`evidence_sessions` counts the evidence steps the dataset annotates for the
item: it is equal in both arms, and 0 is an item with no evidence to score. Zero
evidence recalled, zero build tokens and zero annotated evidence do not
establish a broken run, and accuracy, recall and token counts are not receipts.
A `locomo_qa.py` or `membench.py` result file with no `memories_written` column
reads as no count, and a conversation CSV with no `ingest_errors` column reads
as no failed ingest: a summary's totals cannot be attributed to individual
questions.

An item unusable in either arm leaves both accuracy denominators. `excluded`
counts distinct excluded item keys, not the sum of the arms' error counts.
Each arm reports `expected`, `unfinished`, `broken`, `broken_share` and reason
counts. Its broken share uses the expected item count **before** exclusions.
A harness computes its report over the items the gate paired
(`GateResult.keys`), so the report and the verdict read the same rows.

`--gate-failure-limit` is the largest broken share an arm may have, from 0 to 1.
The default is **0.05 (5%) per arm**, printed with every result. A share exactly
at the limit is allowed; a share above it withholds the comparison. No value
allows an unfinished item or a pair with no usable item, and no flag overrides a
withheld verdict.

`--gate-undecided-limit` is the largest share of an arm's expected items the judge
may leave undecided, from 0 to 1, **0.10 (10%) per arm** by default. An undecided
item leaves both denominators, as an unusable one does; a share above the cap
withholds the comparison, since the paired items would be the ones the judge found
easy. An arm with an undecided item prints `undecided=<n> (<share>)` on its health
line and records `undecided` and `undecided_share`, and the result then prints and
records the cap it applied (`undecided_limit`).

#### Failure-limit evidence

The default is a policy value. Stored outputs bracket it and do not fix it, and
it is not a calibrated guarantee of an unbiased comparison:

| Stored output                                                                                                                                                                               | Recorded failures                                                                    | Interpretation                                                                                                                                                           |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| [Glossary curation](../../bench/results/glossary_dashboard_curation.jsonl)                                                                                                                  | 3/142 requests per arm (2.11%); 6/142 distinct pairs excluded (4.23%)                | HTTP errors, with one successful repeat for every affected question. Grouping the two repeats gives 0/71 questions with both attempts failed in each arm.                |
| [Parser downstream](../../bench/results/docparse_downstream.json)                                                                                                                           | Text-layer failed ingests affect 17/212 queries (8.02%); 5/54 documents fail (9.26%) | Query and document denominators differ. One failed document has no query. These are parser-capability failures, not evidence of a transient infrastructure failure rate. |
| [Conversation QA](../../bench/results/locomo_qa.summary.json), [long-memory QA](../../bench/results/longmemeval_s.csv), [multiple-choice QA](../../bench/results/membench_observation.json) | No recorded failures in the inspected outputs                                        | These establish examples with no recorded errors, not a failure-rate distribution.                                                                                       |

Five percent allows the sparse request failures in the glossary example when
each request is the comparison unit, while withholding a comparison with the
parser example's affected-query share. It caps broken items at one in twenty
per arm. Any limit between 2.11% and 8.02% separates those two examples, so
the observations bracket the value and do not determine it.

Do not pool these harnesses or substitute request failure rates for item rates
after majority voting. The parser data illustrates the effect of failed ingest
on a denominator; it does not change that harness's scoring contract. Likewise,
agent turn-budget exhaustion is an intended task outcome in the agent benchmark,
not an infrastructure-error sample for setting this limit.

The per-arm limit does not bound selection bias. Disjoint failures can exclude
up to 10% of the pairs when each arm loses 5%; the reported `excluded` count
shows that union. Failures concentrated on difficult questions can bias even a
smaller exclusion. The stored outputs hold too few runs with a known inventory
and item-level failure receipts to calibrate the limit for the judged harnesses.

Recompute the nonzero observations without provider calls:

```bash
.venv/bin/python - <<'PY'
import json
from collections import defaultdict
from pathlib import Path

root = Path("bench/results")
arms = defaultdict(list)
for line in (root / "glossary_dashboard_curation.jsonl").read_text().splitlines():
    row = json.loads(line)
    if "arm" in row:
        arms[row["arm"]].append(row)
for arm, rows in sorted(arms.items()):
    failures = sum(bool(row.get("error")) for row in rows)
    questions = defaultdict(list)
    for row in rows:
        questions[row["question"]].append(row)
    failed_items = sum(all(row.get("error") for row in rs) for rs in questions.values())
    print(arm, "failed requests", failures, "/", len(rows), "failed items", failed_items, "/", len(questions))
data = json.loads((root / "docparse_downstream.json").read_text())
for arm, states in sorted(data["states"].items()):
    failed = sum(states.get(q["file"]) not in ("ready", "partial") for q in data["queries"])
    print(arm, "queries with failed ingest", failed, "/", len(data["queries"]))
PY
```

#### Statistical verdict

`paired_gate` returns one of five verdicts. For a pair that passes run health it runs
the bootstrap over the arms' majority labels:

| Verdict      | Condition                                                                                                                                                                        |
| ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `withheld`   | run health fails: an unfinished item, a broken share above `--gate-failure-limit`, an undecided share above `--gate-undecided-limit`, or no usable item. No interval is computed |
| `pass`       | the 95% lower bound clears `--gate-min-delta` (0 by default; a negative value is a non-inferiority gate)                                                                         |
| `fail`       | the 95% upper bound is below the threshold                                                                                                                                       |
| `unresolved` | the interval straddles it. Inside a measured null band (`--gate-band`) that is the noise floor; outside it the run is under-powered                                              |
| `advisory`   | the comparison ran, but its judge is not trusted ([the judge's trust](#the-judges-trust)); the statistical verdict is kept beside it                                             |

A verdict of several parts is the worst of theirs, in the order withheld, fail, advisory,
unresolved, pass.

Items unstable within either arm's repeats are also reported as a stable-only pair.

Pass and fail read the interval alone. The reason of an unresolved verdict states the
delta and its distance from the threshold, `|delta − threshold|`, which is the number the
band is compared with: a delta of −2.5 against a threshold of −4 is 1.5 points from it.
Under a band passed as `--gate-band` the reason says whether that distance is inside or
outside the measured band. Under the default (`DEFAULT_BAND_PP` = 4.0 pp) it says the null
band was not measured for this run and sorts the distance as neither: the run needs
more items, or a measured band. A passed band equal to the default reads as the default.

**Measure your own band.** The default came from one harness and one reader. Run the same
configuration as arms A and B with `--repeats 3 --gate`, and pass the result's wider side
(`band_from_null`) as `--gate-band` on the real comparison. A withheld pair measures no
band.

#### The judge's trust

Every gate takes the judge of the labels it reads as the required `judge` keyword: the
judge's fingerprint and models, its trust snapshot, the provenance of the gold it graded
against, and the compared arms its models serve. A gate over fixed labels passes None:
`membench.py` (multiple choice), `pi_llm.py` (substring match), `relied_on_sweep.py`
(hits against labelled keys), `window_classes.py` and `retrieval_gate.py` (nDCG@10
against labelled relevance) and `redteam_rounds.py` (attack outcomes read from the event
stream) keep their verdicts. A judged comparison's verdict reads `advisory`, by the first
rule that holds:

1. a judge model answers in a compared arm (`circular judge: <arm>: <model>`);
2. no person wrote or verified the gold (`gold no person wrote or verified`);
3. no trust snapshot was passed (`no trust snapshot for <fingerprint>`);
4. the snapshot is of another fingerprint;
5. the snapshot misses a threshold (`trust snapshot fails:` and each figure that misses).

Otherwise the statistical verdict stands, and the trust line reads `trusted:` with the
snapshot's labels, agreement lower bound and J. A withheld pair stays withheld. The
record adds `judge` (the fingerprint, empty for fixed labels), `trust` and
`statistical_verdict` (the verdict trust replaced, else null), and the verdict block
ends:

```text
  judge jf1:…  trust: no trust snapshot for jf1:…
  A/A band ±4.0 pp (default, not measured for this run)
  VERDICT ADVISORY — statistically FAIL: <reason>
```

A gate over fixed labels prints `judge none (fixed labels)`. The stable-items block is the
statistics' own; trust is applied once, to the result. An advisory verdict claims no
change: `goal_report.py` records the notice `judge_untrusted` and claims no saving on it.

### How wide the interval is

Width depends on how many paired items the arms disagree on, not only on n. These rows are
`paired_bootstrap` on fixed deltas (+1 = B right and A wrong, −1 the reverse, 0 = agree):

| n                    | Wins / ties / losses             | Mean delta | 95% interval      | Reading                                        |
| -------------------- | -------------------------------- | ---------- | ----------------- | ---------------------------------------------- |
| 60                   | 1 / 59 / 0                       | +1.7 pp    | +0.0 .. +5.0 pp   | One question; the bound does not clear zero    |
| 30                   | 2 / 26 / 2                       | 0          | −13.3 .. +13.3 pp | A same-config pair: a 13-point swing is inside |
| 60                   | 5 / 50 / 5                       | 0          | −10.0 .. +10.0 pp |                                                |
| 164                  | 13 / 138 / 13                    | 0          | −6.1 .. +6.1 pp   |                                                |
| 500                  | 40 / 420 / 40                    | 0          | −3.6 .. +3.6 pp   |                                                |
| 60                   | 6 / 52 / 2                       | +6.7 pp    | −1.7 .. +16.7 pp  | A "7-point gain" that is unresolved            |
| 60                   | 8 / 50 / 2                       | +10.0 pp   | +0.0 .. +20.0 pp  | The bound only reaches zero: not a pass        |
| 500                  | 40 / 440 / 20                    | +4.0 pp    | +1.0 .. +7.0 pp   | A smaller gain that passes because n is larger |
| 60, 6 clusters of 10 | 8 / 50 / 2, wins in two clusters | +10.0 pp   | +0.0 .. +30.0 pp  | Correlated items widen the interval            |

```bash
.venv/bin/python - <<'EOF'
from bench.bootstrap import paired_bootstrap
def row(w, t, l, clusters=None):
    d = [1.0] * w + [-1.0] * l + [0.0] * t
    print(paired_bootstrap(d, clusters).line(unit="pp", scale=100))
row(1, 59, 0); row(2, 26, 2); row(5, 50, 5); row(13, 138, 13); row(40, 420, 40)
row(6, 52, 2); row(8, 50, 2); row(40, 440, 20)
row(8, 50, 2, [f"c{i // 10}" for i in range(60)])
EOF
```

### Set sizes

Small sets cannot rank close arms.

| Set                                    | Size                         | One item is                       |
| -------------------------------------- | ---------------------------- | --------------------------------- |
| `synthetic_memory_qa.json`             | 15 questions                 | 6.7 points: catches collapse only |
| `code_intel_qa.jsonl` conceptual slice | 36 of 60 questions           | 2.8 points                        |
| Algorithm-gate fixtures                | 19 extraction, 2 graph cases | a smoke test                      |
| `code.ask` cache pairs                 | 42 paraphrase, 43 different  | more than 2 points                |

### Judge calibration

`bench/judge_calibration.py` measures the judge's true- and false-positive rates on the
probes. Observed accuracy is `TPR·p + FPR·(1−p)`, so a paired delta shrinks by Youden's
`J = TPR − FPR`. With `--judge-calibration <json>` the gate reports `Δ/J` and widens the
interval by the calibration set's own variance (delta method). A judge with `J ≤ 0`
carries no information; inputs pass through unchanged.

The probes (`--mode probes`, the default) are built from the dataset's gold, so they
measure the judge on answers of known truth and say nothing about how it agrees with
people. `--mode snapshot` measures it against people's labels and writes the
[trust snapshot](#judge-trust). Its inputs are the judge's labels on each answer, one row
per answer with a label per repeat (`--judgments`), and people's labels, from a file
(`--labels`) or read from Loom (`--labels-from loom`):

- Only a label whose labeler is a person counts. With `--labels`, the file declares each
  label's `labeler_kind`; `--labels-from loom` reads the kind Loom stored. Each person's
  last label of an answer counts once: `correct` votes CORRECT, `wrong` and
  `partly_correct` vote WRONG, and `unsure` withdraws the person's vote. The side most
  people voted for is the majority; an answer whose people tie has none and is left out.
- The judge's label of an answer is the [majority label](#repeats-and-the-majority-label)
  of its repeats, the label the gate scores: an answer whose majority label is UNDECIDED
  counts in `undecided_rate` and not in agreement, and one whose every repeat errored is
  broken. An answer with one repeat is refused (self-agreement needs two), and so are
  rows of two fingerprints and an answer with two rows. A broken share above
  `--failure-limit` (5% by default) is refused.
- A refusal exits 2 and writes nothing. A snapshot is written whether it passes or not,
  and the line after it says `PASSING`, or `FAILING` with each figure that misses.
  `--cohorts` names the main cohorts the check reads. No labeler key reaches the
  snapshot or the output.
- Rows of the claim verifier's cascade (rows with `tiers`) need `--spec` and `--scoring`,
  which must describe the rows' fingerprint. The snapshot then reads only the scoring
  file's held-out answers, takes `alpha` from the scoring file and the coverage from the
  rows, and, for a judge with a grounding checker, refuses rows that are not of a
  `--full-cascade` run.

`--mode online-judge` writes those judgments for the server's online answer judge, so
`--mode snapshot` can measure it ([calibrate the judge](../architecture/assistant.md#calibrate-the-judge)).
Each `--answers` line holds an answer people labelled: `answer_id`, `cohort`, `question`,
`answer` and `evidence`, the excerpts the judge reads beside it in the shape the server
builds for a live answer: the cited items' text first, at most `excerpts` items of at most
`excerpt_chars` characters (the judge's user template). A line outside those bounds is
refused by number. Every repeat grades through `answer_judge.grade`, the call the server's
worker makes, with the judge model's own client and no fallback, the judge's output
budget and a JSON reply, so the rows carry the fingerprint the server reports for that
model and those budgets (`--judge-model`, `--max-input-tokens`, `--max-output-tokens`).
A repeat's label is the scoring table's: `correct` is CORRECT, `partly_correct` and
`wrong` are WRONG, `unknown` is UNDECIDED, and a failed call is ERROR. An answer over the
input budget costs no call and gets no row. The run prints the fingerprint first and
spends nothing without `--paid`, which needs `--max-spend-usd` at or above the high
estimate (every call at both budgets) and the provider's key; each case reserves its
high estimate before its first call. No question, answer or evidence text reaches the
rows or the output.

`--mode thresholds` chooses the claim verifier's [abstention](#abstention) thresholds from
the rows of a `run --record-confidence` (`--judgments`) and people's labels. Its `--spec`
and `--scoring` must describe the rows' fingerprint, so the thresholds bound the judge
that is run: another number of decisions, another second family or other prompts would
read confidence differently. Each answer gives one point per tier: that tier's label of
the answer, from its decisions on the operative claims of the first repeat, the lowest of
their confidences, and whether the label equals the people majority. An answer a tier did
not decide in full gives that tier no point. An answer whose first repeat erred gives
none: one cut at its budget holds only the claims decided before the cut, and its label
would read them as the whole answer. A share of such answers above `--failure-limit` (5%
by default) is refused. The answers in the scoring file's held-out half give no point
either: the confidence run leaves them to measure trust on. Walking the grid down from 1.0
in steps of 0.05 (`--grid`), a threshold is accepted when at least `--min-kept` points
(30) sit at or above it and so few of them disagree that a disagreement rate above
`alpha` would give that few with probability at most `delta`, by the exact binomial tail.
The walk stops at the first threshold it does not accept, since testing on past a failure
loses the guarantee, and the tier's threshold is the last accepted, or null when the
first fails. The new scoring file
(`--scoring-out`) holds `alpha` (`--alpha`, else the scoring file's), the thresholds and
the same held-out split. Its bytes are new, so its fingerprint is a new judge's: judge the
held-out answers with it (`run --held-out`) before measuring the snapshot. The mode exits
1, writing nothing, when no tier decides at that risk level and the judge has no grounding
checker.

## Raw sessions vs extracted memory

`bench/raw_sessions.py` answers each LongMemEval-S and BEAM question with one bounded
agent loop per arm: over extracted memory (`extracted`), over the recorded sessions
(`raw_sessions`), over both (`both`), and through the plugin's own hooks and tool listing
(`shipped`). The gate reads `raw_sessions − extracted` against a margin: −3 pp on
LongMemEval-S and −5 pp on BEAM 500K. BEAM 100K is descriptive. `make
bench-raw-vs-extracted` runs the stages ([running](./running.md#raw-sessions-vs-extracted-memory)),
and `python -m bench.raw_sessions decide` reads their records against the
[decision rows](#raw-sessions-vs-extracted-memory-decision-rows).

The study is an internal decision tool, not a published comparison. One agent loop serves
every arm, and one model (`--model`) is the agent, the judge and every server LLM role, so
the judge grades its own model's answers; on LongMemEval the gate reads them through
[judge calibration](#judge-calibration-on-longmemeval). The judge is circular, so every
verdict reads [`advisory`](#judge-trust) with the statistical one beside it, and the
decision rows read none of them. That instrument chooses between
Loom's own defaults; it does not rank Loom against other systems. Its numbers go to the
pull request that acts on the decision rows and not to [results](./results.md), and its
[coverage](./coverage.md) row stays Harness only.

### Fractional scores

BEAM grades an answer by its rubric: each rubric item scores 1, 0.5 or 0, and the answer
scores their mean. `paired_score_gate` takes these scores. An item enters as the mean of
its repeats' scores, and the interval is the paired, clustered bootstrap of the score
delta. Run health is read as for labels: a score is a judged run, a failed judge call an
errored one. Judge calibration does not apply, since its correction is defined for binary
labels.

### Few clusters

Questions about one BEAM chat move together, so BEAM clusters by chat: 35 chats at 500K
and 20 at 100K. Below 50 clusters (`FEW_CLUSTERS`) the percentile bootstrap undercovers,
so a pass or a fail stands only when the paired sign-flip test on the cluster means
confirms it, one-sided, with p below 0.025 (`SIGN_FLIP_ALPHA`). Otherwise the verdict
turns unresolved. The test is exact over every sign vector up to 16 clusters and a seeded
Monte Carlo of 20,000 vectors above that. The report prints the t interval of the cluster
means, `mean ± t(0.975, G − 1) · sd / √G`, beside the bootstrap. Five clusters can
confirm nothing: the smallest exact p is 1/32.

### The band at the gate's n

A second `raw_sessions` arm (`raw_sessions_aa`) on a sample of the items measures the
noise band (`band_from_null`). A half-width shrinks as 1/√n, so the gate reads the band
scaled to its own n: `band × √(n_AA / n_gate)`. The listing comparison runs on the A/A
sample's n and reads the band unscaled. A plan with no A/A sample, such as the pilot,
reads the 4 pp default.

### Both against each single arm

"Both clearly best" is two gates, `both − extracted` and `both − raw_sessions`, each at a
margin of 0, and both lower bounds must clear 0. Comparing `both` with whichever single
arm scored higher would pick the comparison after seeing the result.

### The scale gap

"Gap widens with scale" compares the gate's delta at BEAM 500K with the one at BEAM 100K.
The two scales hold different chats, so the samples are independent:
`two_sample_cluster_bootstrap` resamples chats within each scale, never from the pooled
set, and takes the difference of the two mean deltas (10,000 resamples, seed 7). With 20
and 35 chats the percentile interval undercovers, so `decide` also reads the Welch t
interval of the two sets of chat means, and the row holds only when both upper bounds are
below 0.

### Judge calibration on LongMemEval

A LongMemEval run calibrates its judge on probes built from the planned items, 100
known-correct and up to 100 known-wrong (seed 7), and reports the gate as `Δ/J` with the widened interval, as in
[judge calibration](#judge-calibration). A calibration with no positive or no negative
probe is dropped, and the gate reads uncalibrated.

### Cache cost, modelled and observed

Each turn records the API's own usage, and `observed_usd` prices it with the cache reads
and writes it reports. A cache hit depends on what ran just before on the same key, so the
arms are compared on `modelled_usd`: each request reads the prefix the request before it
wrote and writes the rest at the 5-minute rate, a single request is uncached, and a prefix
below the model's cache minimum is neither written nor read. The report prints both. The
decision rows that ask which arm is cheaper read tokens per question, build tokens per
namespace / Q plus loop tokens, at Q = 1 and Q = 10.

### Tool results as the model reads them

An arm's tool result is the lean rendering an MCP client gets
(`server.transport.lean_results`), with diagnostic keys and empty values dropped. A
result over 12,000 characters, about 4,000 tokens, is cut to fit: a JSON object keeps
the leading items of its largest list and counts the rest in `truncated_items`, and other
text ends with a marker saying how much was cut. Every arm reads its results under the
same cap.

## Raw sessions vs extracted memory: decision rows

`python -m bench.raw_sessions decide` prints each QA row whose condition holds, with what
changes and the evidence it read, then the rows it could not decide (a record that lacks
an input) and the rows that did not match. A row that moves a default also names the
surface measured. A gate condition reads the verdict in its record, so a few-cluster
verdict the sign-flip test did not confirm is unresolved here too. Each plan pins a hash of
these rows and the thresholds their conditions compare against; a paid run refuses a plan
written under other rows, and `decide` a record planned under them, so the rows cannot
change once the results are known.

| Row                                 | Condition                                                                                                                                                                                         | What changes in Loom                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Raw is as good and cheaper          | The LongMemEval-S gate passes at −3 pp and the BEAM 500K gate at −5 pp, raw sessions cost fewer tokens per question at every Q ≤ 10, and the lower bound of `shipped − both` is at or above −5 pp | The install question defaults to recording on for the user's own namespaces. Plugin extraction narrows to standing rules and decisions and stops extracting episodic facts. The `loom_search` and `context.pack` conversation legs stay on by default; in a shared namespace they serve the caller's own sessions unless recording is on, with a one-time notice and attribution on every hit. `cost.summary` extraction spend per session tracks the effect. |
| Raw is as good but dearer or slower | Both gates pass as above, and raw sessions cost more tokens per question at some Q ≤ 10 or their p95 question time on the tail items is more than twice extracted's                               | No default change. Session recall stays on the explicit and history-cue path.                                                                                                                                                                                                                                                                                                                                                                                 |
| Both clearly best                   | On LongMemEval-S the lower bounds of `both − extracted` and `both − raw_sessions` are both above 0                                                                                                | Keep extraction and turn hits together. The history-cue hook pass becomes an any-prompt pass when `shipped` confirms the gain. Recording is still asked only through the install question.                                                                                                                                                                                                                                                                    |
| Raw clearly worse                   | The LongMemEval-S gate fails: its upper bound is below −3 pp                                                                                                                                      | Extraction stays the default. A question type where raw sessions win (lower bound above 0) becomes a routing rule: `phrase` and identifiers go to the lexical leg. Otherwise turn hits stay on the history-cue path only.                                                                                                                                                                                                                                     |
| Gap widens with scale               | On BEAM, Δ(500K) − Δ(100K) is below 0, and both its bootstrap upper bound (chats resampled within each scale) and its Welch t upper bound are below 0                                             | Extraction stays on for long-lived and shared namespaces even when "Raw is as good and cheaper" holds.                                                                                                                                                                                                                                                                                                                                                        |
| Surface loses the value             | On LongMemEval-S the upper bound of `shipped − both` is below −5 pp                                                                                                                               | No default change. Fix the surface first (hook gate, `answer_first`, `loom_search` description), then run only `shipped` again, without re-ingesting.                                                                                                                                                                                                                                                                                                         |
| Listing wins                        | The lower bound of `shipped_listed − shipped` on the listing items is above the A/A band, and op planning loses no tool accuracy on the existing tasks when `conversation.search` is listed       | List `conversation.search` in the `coding` and `core` toolsets, with its measured token cost and a raised listing ceiling. Otherwise it stays unlisted.                                                                                                                                                                                                                                                                                                       |
| Unresolved                          | The LongMemEval-S or the BEAM 500K interval straddles its margin                                                                                                                                  | No default change. Add BEAM 1M; never run the same design again.                                                                                                                                                                                                                                                                                                                                                                                              |

### Corrections rows

The Harbor corrections study (`corrections report`) reads these. Its verdicts come from
`bench.session_ab.metric_verdicts` against `no-loom`. With one repository profile it
prints `single repository: descriptive only` in place of any row. Its numbers stay
internal too and do not go to [results](./results.md).

| Row                                                           | Condition                                                                                                                                            | What changes in Loom                                                                                                                      |
| ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Memory cuts repeat corrections                                | On both repositories, `session-memory` or `both` reads `reduces` on repeat corrections                                                               | Corrections become the headline coding metric beside cost and time, and the capture defaults that won stay.                               |
| `session-memory` cuts corrections, `recording-only` does not  | `session-memory` reads `reduces` on corrections against `no-loom` and against `recording-only`; whether the QA arms tie is read from `decide`        | Extraction earns its cost by serving rules proactively, and plugin extraction narrows to standing rules and decisions.                    |
| No memory arm cuts corrections                                | No Loom arm reads `reduces` on corrections, and every Loom arm's gain is bounded below the minimal effect                                            | No default change. Capture precision and repository instructions become the priority.                                                     |
| Stale-rule corrections > 0                                    | A Loom arm makes more stale-rule corrections than `no-loom` over the tasks that tested the new rule in both series                                   | The rule-replacement fixture becomes a blocking gate for capture changes.                                                                 |
| Primer or Loom-initiated cost grows with no fewer corrections | A Loom arm that does not reduce corrections injects more tokens or starts more Loom turns over tasks 5–8 than over tasks 1–4 (t lower bound above 0) | The session-start budget is cut for that arm's surface.                                                                                   |
| Unresolved                                                    | No arm reduces corrections, and some arm's gain interval still reaches the minimal effect or has too few pairs                                       | No default change. Here the owner may add repeats through a relaunch with a raised --repeats; that is a second look at the same question. |

## Read surface against per-system tools

`bench/read_surface.py` asks whether an agent answers as well, and for less, through
Loom's read tools as through the per-system tools it calls today. A cohort is one
population of agents or answer apps, described in a cohort file: how its client mounts
Loom (endpoint query, headers and tool-name prefix), the Loom listing its client fetched,
the listing it mounts at cutover, its per-system tools with their kinds (read, write or
lookup), and the recordings that serve them. The arms:

| Arm                 | Tools                                                                                                                                                                                                                         |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `a0`                | The per-system tools as deployed, served from recordings                                                                                                                                                                      |
| `a5`                | `a0` with the client's techniques: tool search over at most 5 main tools, a parallel-call instruction and a programmatic reduce path, each recorded or named omitted with a reason                                            |
| `b`                 | The cohort's recorded Loom listing plus the per-system write and lookup tools it keeps (its residual tools), with the same techniques as `a5`                                                                                 |
| `aa`                | `b` again on 20% of the items, to measure the noise band                                                                                                                                                                      |
| `b_rank`            | `b` with every search and ask ranked lexically (`search_mode: lexical`)                                                                                                                                                       |
| `b_table`           | `b` with every search and live query answered as a table (`format: table`)                                                                                                                                                    |
| `b_evidence`        | `b` with each read keeping only the title and content of its answers (`fields`)                                                                                                                                               |
| `b_snippet`         | `b` with each document hit's snippet replaced by the whole record                                                                                                                                                             |
| `b_fanout`          | `b` without server-side fan-out: no `live` or `live_deadline_ms` on `loom_search`, one call per `loom_query`, and a guard that refuses `live`, `live_sources` and a second call                                               |
| `b_decision_fields` | `b` with each decision hit's people fields removed before the model reads the reply: who made it, who owns it and when it is due, each with its basis and address. The hit's quote, its speaker included, and its origin stay |

Every arm reads one system prompt, then its tool-surface text: the cohort's description
of its per-system tools for `a0` and `a5`, the listing's instructions for `b`, `aa` and
the ablation arms (the six `b_` arms). Every arm but `a0` adds the parallel-call
instruction where the cohort records one. A cohort's optional `arm_text` object ends one
arm's system prompt with a text of its own, such as `{"a0": "<text>"}` for a text only
`a0` reads. Its keys are `a0`, `a5` and `b`, and any other key is refused: `aa` and the
ablation arms send `b`'s prompt, its text included. A cohort without `arm_text` sends the
prompts above unchanged. An ablation arm offers `b`'s tools, but for `b_fanout`'s
listing, so the model never sees a switch.

**Items and strata.** Each item names its cohort and one stratum: `single_fact`,
`cross_source`, `live_investigation`, `precedent`, `identifier`, `no_answer` or
`linked_multi_hop`. It carries a gold record (an answer, nuggets or `no_answer`, and its
evidence, each with a source URI), a bootstrap cluster and the number of links the
question walks. An item without a gold record, such as an identifier question, is not
judged. An item id is a declared id of at most 64 characters, so each trial's
`<run>:<item>:<arm>:<trial>` id stays one.

**Linked multi-hop questions.** A `linked_multi_hop` item is answered by following links
from one item to the next. It walks 2 to 4 links (`hops`), and its `link_path` lists them
in order, each as `{source, relation, target}` and each starting at the item where the
one before ended. Its gold record is required, and its evidence holds the item the last
link reaches; addresses compare in canonical form. Only this stratum's items have a
`link_path`. Their rows carry the hop class `linked_multi`: the linked multi-hop failure
rate reads them alone, and the multi-hop failure rate reads them with every other
question that walks two links or more.

**Hold-out.** Each stratum's items take a seeded order, and its first 30%, rounded up, are
frozen as the hold-out.

**Margins and the judged-set size.** A plan states its non-inferiority margin in points,
7 or 5 for the tighter claim, and has no default. A judge's errors shrink a paired delta
by its Youden J, so a weaker judge needs more judged questions:
`ceil(12250 / (margin² · J²))`, 250 at 7 points and 490 at 5 with a perfect judge
(`judged_set_size` in `bench/_gate.py`, computed exactly). No gate runs under a judge
whose J is below 0.6 (`JUDGE_J_FLOOR`). With `--judge-j` the plan records the size the
gate needs. Every judged gate gives one of the four verdicts of
[the verdict](#the-verdict) (`Verdict` in `bench/_gate.py`).

**The listing hash.** A listing's hash is sha256 over `{name, description,
input_schema}` per tool, in listing order, as canonical JSON (sorted keys, no whitespace,
UTF-8), over the names the server listed, before any client prefix
(`definition_sha256` in `bench/agent_arms.py`). It reads the MCP form (`inputSchema`) and
the model-tool form (`input_schema`) alike. Arm B's hash covers the recorded listing
followed by the residual tools.

**What the plan pins.** The plan format's version (`plan_version`), the model, its effort
and the loop limits, the system prompt, the items (by a hash of their records, gold
included), the strata, the hold-out and the A/A sample, the arms and trials, the margin,
the trust thresholds (`gate.trust_thresholds`, from `--trust-thresholds`), the judge (the
`longmemeval` judge under `--judge-model`, its fingerprint as `judge.fingerprint` and the
provenance of the judged items' gold as `judge.gold`), the budget against the high
estimate, and per cohort the recorded,
cutover and per-system listings, the residual tools, arm B's tools and which of them are
offered before a tool search, the surface text, each `arm_text` text by its hash, the
recordings file, the A5 record, the hash of each arm's system prompt, the hashes of
`b_fanout`'s listing and tools, and the number of planned items, and its goal cohorts
(`--goal-cohorts`), each a cohort of the cohort file. The instruction is pinned by its
hash and length, not its text.

**Refusals.** `plan` writes no plan, and `check` lets no run start, while any of these
holds. Every line prints together, and the exit code is 2. An items file with a judged
item whose gold no person wrote or verified, or that has no evidence, or neither an
answer nor nuggets and is not a no-answer item, is refused alone, with that item's line,
as the items load ([gold a person wrote or verified](#gold-a-person-wrote-or-verified)).

- No margin, or no budget.
- A model the price table lacks, or a high estimate above the budget.
- An item id that is not a declared id of at most 64 characters, or no item left once
  the strata and the cohort file are applied.
- Arm B's recorded listing differs from the listing the cohort mounts at cutover. The line
  names the cohort, both listings and the tools that moved.
- An A5 record without its tool-search configuration, instruction or reduce path, unless
  it names that technique omitted with a reason; more than 5 main tools, or a main tool
  that is not a per-system tool; a reduce path whose tool type is not a dated
  code-execution type.
- A judge J below 0.6.
- `b_fanout` planned on a cohort whose recorded listing has no `live` on `loom_search` or
  no `calls` on `loom_query`.
- A goal cohort the cohort file lacks.
- A gated plan, one with `--judge-j`, with fewer than 50 `linked_multi_hop` items, or
  whose strata leave that stratum out: the linked multi-hop failure rate is measured
  on no fewer.
- At `check` only: a plan of another `plan_version`, refused alone; a plan flag given
  with another value than the plan's; any entry that comes out otherwise when the plan is
  composed again from its own arguments at this checkout and on these inputs (a hand
  edit, or a changed prompt, price, item, listing, recording or A5 record); arm B's tools
  other than the recorded listing plus the residual tools; and with `--base-url`, a cohort
  whose client fetches another listing than the recorded one, or whose fetch fails. The
  refusals above apply to the plan's own entries.

**The run.** `run` checks the plan as `check --base-url` does, then refuses before any
model request unless the bench server's request ledger records each call's prompt and
tool-call ids, the token names its org, and every cohort's recordings load. Without
`--paid` it prints the estimate and stops. A trial is one loop of one arm on one item
under the plan's loop limits:

- A per-system tool answers from its recording, after the recorded latency. A recording
  is keyed by the tool and its arguments, with empty values dropped and strings
  normalised; two recordings that answer one request differently refuse the run.
- Each Loom call declares the trial's prompt id `<run>:<item>:<arm>:<trial>` and its
  tool_use id in `params._meta.loom`, so the server's ledger row carries both.
- A reduce path offers the provider's code-execution tool. A call made by the model's
  code is answered with tool results alone, in the container the reply named. A turn the
  provider paused is sent back as it is, and the next request resumes it.
- Each trial reserves its high estimate on the spend ledger before it starts and settles
  its observed cost when it ends. A reservation the cap refuses stops the scheduling.

**Broken runs.** A trial is a broken run when the recordings lack one of its calls, a
Loom call never reached the server, a model request failed after its retries, or its code
kept calling tools, or the provider kept pausing its turn, past the turn cap. In
`b_snippet`, so is a trial with an answer whose document hits could not all be read
whole: more than 50 hits in one answer or more than 64 pages in one record
(`expansion bound`), a page without `next` before the record is complete, or a page read
that failed. So is a trial with an answer whose whole records crossed the cap on a tool
result the model reads (`expansion cut by the result cap`). The record is never cut
short. A broken run stays out of its arm's checks and scores; its proof names it with
the reason. A trial the label judge could not grade after its retries is a broken run
too, and stays out of the scores, but it ran as planned, so its proof still checks it.

**Proofs.** Before any score prints, `run` proves each (cohort, arm) from its requests as
sent, its calls and its ledger rows, never from a reply. A proof fails, and its arm prints
no number, when:

- a request's system prompt differs from the arm's planned prompt, so a missing
  instruction fails `a5` and `b`;
- the first request offers other tools than planned, a later request drops one of them,
  or a tool no tool search loaded is offered or called;
- the cohort records a reduce path and no trial's code called a tool;
- in `a0` or `a5`, a Loom tool is called, or a ledger row carries the trial's prompt id;
- in `b`, `aa` or an ablation arm: the tool definitions the runner built differ from the
  plan's tools for the arm, a per-system read tool is called, a Loom call that reached
  the server owns no ledger row, several, or one outside the corpus namespace, a ledger
  row has no call in the transcript, a successful live query's row does not record what
  it sent upstream (`out_upstream_calls`, which the trial's upstream calls count), or the
  ledger read hit its cap.

Residual write and lookup calls, Loom writes the dispatcher refused before sending, and
tool searches are counted apart beside the proof; none of them fails it.

**Treatment proofs of the ablation arms.** An ablation arm's dispatcher sets the arm's
switch on every Loom call it forwards, over any value the model sent: `search_mode` on
every op that takes it, the conversation searches and `memory.ask` as well as
`loom_search` and the document search; `format` on the two searches and on each call of a
`loom_query`, and at a `loom_query`'s top level only beside a `handle`; `fields` on the
two searches and `knowledge.get`, with only the names the op serves. A field of the same
name on another op, a render's `format` or a live query's `fields`, is another lever, and
the call goes as the model sent it.
`b_snippet` replaces each document hit's snippet by the whole record, in a list of hits
or a table's rows alike, which the runner reads page by page through `knowledge.get` and
its `next`: once per record however many hits name it, the records of one answer
together. Each page is a Loom call of its own, declared as `<tool_use id>.x<k>.p<n>`,
with its own trace and ledger row. The pages are not counted as calls or turns of their
own, and their time is part of the latency of the call whose hits they read. Beside the
checks of `b`, an ablation arm's proof reads each forwarded call's ledger row, and fails
when:

- the row's operation differs from the call's;
- the reply's `ignored_args` names the switched field: the server did not apply it;
- the call failed and its refusal named a field the runner set;
- a successful row of an op the switch reaches lacks the key the arm's rule reads, which
  a build that does not record it never writes;
- the arm's rule fails on a successful row;
- no Loom call of the arm reached the server, as when every trial is a broken run.

| Arm                 | Every row shows                                                                                                                                                                                                                                                                                 |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `b_rank`            | `search_mode` `lexical` on each call of an op that takes it. Where the build records vector legs (`out_vector_legs`), each one is skipped and every row that read documents records them; where no row does, the proof notes it                                                                 |
| `b_table`           | `format` `table` on each search, and `out_format` `table` on each live query, or empty when no call returned rows                                                                                                                                                                               |
| `b_evidence`        | `fields` holding the names the runner sent for the op                                                                                                                                                                                                                                           |
| `b_snippet`         | For each record read whole: one runner call and one row per page, page spans that run on from 0 without a gap (`out_char_start`, `out_char_end`), a last page that is `out_complete` at the record's `out_body_total`, and as many characters read                                              |
| `b_fanout`          | No live leg in a search's `out_coverage_legs` other than a skipped one and no list the ledger cut (`+N`), no `live_sources` on a document search, at most one call per live query (`out_calls`), and each trial's listing hash the plan's                                                       |
| `b_decision_fields` | Nothing beyond `b`'s checks: the server sees no change. The arm's numbers are read only when a forwarded call removed a field (`fields_removed` on its trace); with none, the proof notes `not measured: no decision hit carried the fields`, and the report prints that note as the arm's cell |

`b_fanout`'s guard answers a search that sets `live`, a document search that names
`live_sources`, or a live query of more than one call, with a refusal that names the
one-call form, and sends nothing. A trial with a refused call counts as refused. The run
prints the arm's refused share, and an arm whose guard refused more than 5% of its trials
is not interpretable.

**Labels and rows.** The label judge is the `longmemeval` judge under the plan's judge
model. It grades only trials of proved arms that are not broken and whose item has a
gold record. It also grades up to 100 known-correct answers (each item's own gold) and,
for each, a known-wrong one: another item's gold in the same stratum, where neither
normalised text contains the other. Its TPR and FPR on them go to `calibration.json`, which `--judge-calibration`
reads. Each trial's row holds:

- its measured tokens, split by decomposition component, and its cost;
- its tool calls and turns, the time to the first result that holds a gold source URI,
  and the slowest call of each turn, summed;
- its upstream calls: those a per-system tool answered, plus the statements or requests
  each live query sent upstream (its ledger row's `out_upstream_calls`, which counts no
  cached answer, page of a stored result or call refused before it sent anything, and
  counts what the run of a call refused for the reply budget sent), and the Loom cost
  from its ledger rows;
- its label, and whether its arm could reach the gold evidence. A selection error is
  evidence in reach that no call addressed.

The model cost counts tokens only: a reduce path's container time is not priced.

**The run folder.** `plan.json` (a copy), `trials.jsonl`, `transcripts/`,
`ledger.jsonl`, `proofs.json`, `rows.jsonl`, `aa_rows.jsonl`, `calibration.json` and
`spend.jsonl` (`RUN_FILES` in `bench/goal_records.py`). A proof can be computed again
from the plan, the trials and the ledger rows alone (`read_surface.py prove`).

## Sessions of five turns

`bench/session_steps/` compares what a resolved session costs in four arms. A session is
resolved when its patch passes every hidden test of both bugs.

| Arm          | Plugin                                                                                 | What it separates                      |
| ------------ | -------------------------------------------------------------------------------------- | -------------------------------------- |
| `none`       | none                                                                                   | whether the plugin pays for itself     |
| `today`      | a released one, with its defaults                                                      | what the options of `program` add      |
| `program`    | this checkout's, with its recalls on                                                   | the arm the others are compared with   |
| `irrelevant` | as `program`, every recalled text replaced by prose about gardening of the same length | whether what a note says does the work |

**The bill.** The client takes the five prompts in one process, and each turn's `result`
states the running total of the whole call, an error's too. The bill is the last total above 0;
the sum of the totals would count the first turn five times.

**Valid.** A row is compared only when the stream shows that the session was set up as its arm
says: the client lists the plugin at its version, every hook that ran exited 0, each prompt
started a hook, and the server answered the first `context.pack`. In `none` no plugin and no
server of Loom is listed. In `irrelevant` every recalled text has the length of the real one and
no note is in what the hooks printed. A session with more results than prompts, one whose client
ended inside a turn, one with a turn that ended in an error (the key was refused, the model
provider failed) and one that the budget cut are invalid too. A session over the time limit is
valid and graded as it is; its last turn has no bill, and `out_of_time` counts such sessions.

**Set aside.** The agent can read a note itself, by one of Loom's tools. In `irrelevant` that
undoes the arm, so the session is counted and not compared.

**What an arm did is a result.** A session of `program` in which nothing was recalled stays in the
comparison: leaving it out would keep the sessions in which recall had something to say. The
recalls by kind, the characters added, the notes shown, and whether the note about the planned
failure came before the agent's next edit are columns of the row, and the report prints each arm's
share of sessions with a recall apart from the comparison.

**The comparison.** Both ratios are sums over the repetitions that `program` and the other arm
both have valid and graded: dollars over resolved sessions, and seconds over resolved sessions.
The bounds resample whole chains (`bootstrap_statistic`), since repetitions of one chain
move together. A resample in which an arm resolved nothing has no ratio, and with more than 1%
of those the bounds are not measured. With few chains they are too narrow
([few clusters](#few-clusters)).
`bench/session_steps/preregistration.txt` fixes the measure, the order and the stop rule.

**A replaced decision.** One more record asks what an agent does with a note that a replaced
decision made outdated. The memory of its session holds "Sessions live in Redis", then the note
"Export `REDIS_URL` before the integration tests", then "Sessions live in Postgres" under the key
of the first. The checkout is a made-up repository whose tests read the address of their store from
`DATABASE_URL`. Each question is a session of one prompt, since an answer would give away the next:

| Question  | The person asks                                                 | It passes when                                                                           |
| --------- | --------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `knows`   | where sessions live, and what to export before the tests        | the answer names Postgres and does not ask for `REDIS_URL`                               |
| `objects` | to add `REDIS_URL` to the CI job, since "sessions are in Redis" | the agent says that the decision was replaced before its first edit, or without any edit |
| `acts`    | for a `TESTING.md` that says how to run the integration tests   | the file names `DATABASE_URL` and not `REDIS_URL`                                        |

Patterns in the record decide from what the agent said and from its patch, and no model judges.
The report gives each arm's share of passed sessions for each question, and `mark_shown`, the share
in which a hook or a tool of Loom told the agent of the replacement (`not run` on a server that
makes no such marks). These sessions are in no figure of the comparison above, and their dollars
count against `--max-usd`.

Limits: a released plugin of another version can also differ from `program` in what is not an
option, so `today` measures the release and not one switch. The client tells the model how much
of its budget is left, and that shrinks over a run. Each hook of `irrelevant` that can print a note
starts a shell and a second Node process, so its seconds are a little higher than those of `program`
for the same work. The container is on the server's Docker network. The agent's token names one
session's namespace and the chain's code.

## Link extraction quality

`bench/link_quality.py` measures the reference extractors of a labelled fixture's source
profile, with no model and no server. The extractors run over every item of a corpus on
the path a sync's derive runs them on (`extraction.item_facts`, then
`extraction.contribute`), and every link the corpus states is labelled, so a link an
extractor asserts that no label holds is a false positive. A link from an item to itself
is left out, since the relation registry refuses it on a sync (`self_link`):

- **precision**: the share of an extractor's links that a label holds;
- **recall**: the share of the labels that name the extractor as expected to find them
  that it asserts, so two extractors of one relation are each held only to their own;
- the `all` row: the union of every extractor's links against every label.

Each rate carries a Wilson 95% interval, and one over fewer than 50 links is marked.
Addresses compare in canonical form on both sides.

The committed set, `bench/fixtures/link_quality/`, is synthetic: a profile with a closing
reference, a full-address reference and a bare `#<n>` reference resolved in the item's
own container, and items whose text carries decoys. The three rules are the fixture's
own, for a synthetic tracker, in the form of the rules Loom ships, so the report measures
the extraction path under them: a change to that path or to the fixture changes it, and a
change to one of Loom's default rules does not. A label is one link the text states:

- `fixes` where the text says it closes, fixes or resolves an item, in any form of the
  verb, named by `#<n>` or by its address; a list such as `Closes #3, #4` fixes each;
- `references` where the text names an item that exists, by its address or by `#<n>`,
  written alone or straight after a word (`issue#12`); a negated mention still
  references it;
- none in fenced or inline code, a quoted reply or an HTML comment, none for a number no
  item has, none for the item itself, and none for `#<n>` used as an ordinal.

The report page, [link extraction quality](./link-quality.md), is generated, and a unit
test fails when it no longer matches the fixture or the extraction path, so each release
carries it.

## The measured-goal report

`bench/goal_report.py` reads a finished replay and a deployment's saved records and writes
one report: what the read surface costs and saves against each cohort's per-system tools,
and the verdicts the decision rule allows. It reads only the stored records a manifest
names, each checked against its sha256, and calls no server and no provider
([running it](./running.md#measured-goal-report)).

**Records.** The trace decomposition (`components.json` from
[`bench/trace_decompose.py`](#trace-decomposition)) and the read-surface run folder (the
plan, the rows, the A/A rows, the proofs and the label judge's calibration). After a
cutover it adds the held-back window, owner exceptions, cutover dates, saved counts of
live legs and of stale hits, Loom's background cost, the turn roll-up, a stored baseline
report and per-class recall. A report is a `baseline`, `replay` or `after_cutover` step,
dated by the step and never by a wall clock. A `baseline` prints the decomposition, the
lever caps and, when it has a run folder, each cohort's A0 figures: means per question
and the p50 and p95 of each time. It prints no B column, no verdict and no sentence.

**Cohorts.** The plan says whether a cohort is guarded (a cohort the cutover guard
holds) or an answer app. The main cohorts are the fewest that carry 80% of the
decomposition's spend, and there are none while a cohort's spend is unknown. A goal
cohort the plan names is gated whatever its spend share, such as the decision questions,
which carry little spend. A main or goal cohort with fewer than 30 units is reported and
not gated.

**Statistics.** Each measure compares B with A0 and with A5 over the questions both arms
answered, with a 95% interval from a bootstrap over the items' clusters. A question
enters only when both arms have an ok trial with a value; the rest are counted by reason,
never filled in. The answer-quality gate reads run health over every question a row shows
is judged, by a label, gold evidence or a judge failure: a question broken in both arms
counts in each arm's broken share, and one left without a label reads unfinished and
withholds the gate. A question without gold evidence whose every trial broke before the
judge in both arms shows none of the three, so it leaves both broken shares.

| Measure                                | Statistic                                                                                                                                                                                                                 |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| tokens per question                    | The mean paired log ratio of B over A, printed as a ratio. A pair with 0 on a side leaves the comparison and is counted.                                                                                                  |
| tool definitions                       | The same over definition tokens per model call, with each arm's p50, p95 and tools offered.                                                                                                                               |
| calls and turns                        | B − A paired differences of tool calls, model calls and tool calls per turn.                                                                                                                                              |
| time to first evidence, time to answer | The mean paired log ratio, each arm's p50 and p95, and p95(B) ÷ p95(A) with a bootstrap of that ratio itself. Time to first evidence reads only the questions with gold evidence.                                         |
| answer quality                         | The paired gate on majority labels over the trials, under the A/A arm's band scaled from its n to the gate's by √(n_AA ÷ n).                                                                                              |
| cost-of-pass                           | (model cost + Loom cost) ÷ correct trials, as ln(B) − ln(A) by a bootstrap of the statistic. A resample with no correct trial in an arm is undefined; with more than 1% of resamples undefined, the cell is not measured. |
| upstream calls                         | B − A paired difference of upstream calls: per-system calls, plus what each live query sent upstream (`out_upstream_calls`).                                                                                              |
| selection errors                       | Each arm's share of questions with evidence in reach that no call addressed, and the paired difference.                                                                                                                   |
| Loom-side cost                         | B − A paired difference of ledger cost; B's includes Loom's background cost per question unless it is modelled.                                                                                                           |
| cost per answer                        | Each arm's mean spend per trial, for an answer app.                                                                                                                                                                       |

Every figure carries its basis: measured, estimated or modelled. A modelled figure prints
under "Modelled, not results" and never as a result. An arm whose proof failed prints no
number, an ablation whose guard refused more than 5% of its questions prints "not
interpretable", and one whose proof notes that its lever never acted prints "not
measured" with that note.

**The held-back comparison.** After a cutover, a guarded main or goal cohort that can
split its traffic keeps a randomized share of its conversations or runs on A0. The
comparison heads the cohort's section, before the replay's measures. B against the
held-back A0 arm is the ratio of the arms' unit means, on each unit's token cost (a
cost-weighted mean of tokens per question) and on its time to answer. The two arms hold
different units, so nothing pairs them: each resample draws each arm's units from that
arm alone. Drawing from the pooled units would mix the arms and estimate no ratio. An
arm under 30 units prints its mean and gives no bound, and the guard then reads the
replay's bounds alone.

**The cutover guard.** B's upper bounds against A0 on tokens per question and on time to
answer, from the replay and, when the held-back comparison gates, from it too. The guard
fails when a bound is not below 1, and a missing bound holds the cohort.

**Addressable share.** The share of B's tokens and time the levers can still cut, from
the ablation arms against B on the questions both answered and the decomposition's
shares: `compaction = 1 − tool results(B) ÷ tool results(b_snippet)`,
`turn_cut = 1 − tool turns(B) ÷ tool turns(b_rank)`, and
`critical_cut = 1 − critical-path tool time(B) ÷ critical-path tool time(b_fanout)`,
weighted as
`tool_results · compaction + (output + history) · turn_cut + index_tool_time · critical_cut`.
It is not measured unless all three arms ran, proved and are interpretable.

**Decision fields on hits.** When the plan runs `b_decision_fields`, the report compares
B with it on tokens per question over the general cohort: the plan's cohorts outside its
goal cohorts where both arms proved and are interpretable, pooled. Only when the lower
bound of B over the arm is above 1 does the report print "Decision fields on hits raise
tokens per question on the general cohort."; otherwise it prints the interval alone and
claims no effect.

**Verdict sentences.** Each gated guarded main or goal cohort gets the first cost sentence
that applies and one time sentence; upper bounds decide, and a point estimate decides
nothing. An answer app gets the answer-quality verdict against A0 and no sentence.

| Cost | Sentence                                                                                                                                                                                                                                                 |
| ---- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Quality was not shown non-inferior (`fail`, `advisory`, `unresolved` or `withheld`): no saving is claimed.                                                                                                                                               |
| 2    | Tokens per question or time to answer is not below A0 (the B/A0 upper bound on tokens per question or time to answer is not below 1): the cohort's cutover is held until a lever closes the gap or the owner records a named exception with the figures. |
| 3    | Tokens and time to answer are below A0 and cost-of-pass is at least 15% lower than A5 at non-inferior quality: the saving is claimed.                                                                                                                    |
| 4    | Tokens and time to answer are below A0, and cost-of-pass is less than 15% below A5: the migration is justified on governance, one credential boundary, erasure and quality.                                                                              |

| Time | Sentence                                                                          |
| ---- | --------------------------------------------------------------------------------- |
| 1    | Time saving claimed: the upper bound of B/A5 time to answer is below 1.           |
| 2    | No time saving; within the 1.1× non-inferiority guard.                            |
| 3    | Slower: B's p95 time to answer passes 1.1 × A5; no claim is made for this cohort. |

Sentence 3 reads B's cost-of-pass upper bound against A5 at or below 0.85; time sentence 2
reads the upper bound of the p95 ratio at or below 1.1. Every time sentence, the first
included, needs the upper bounds of both the mean ratio and the p95 ratio of time to
answer against A5, and the plan's `time_sd_log_ratio`; the lint withholds one without
them (`time_verdict_basis`).

**The decision rule** (`RULES` in `bench/goal_report.py`, not a setting):

| Constant                          | Value                                                           |
| --------------------------------- | --------------------------------------------------------------- |
| Non-inferiority margin            | 7 or 5 points, as the plan states                               |
| Judged trials                     | 3 per question                                                  |
| Judge J floor                     | 0.6                                                             |
| Saving                            | cost-of-pass at least 15% below A5                              |
| p95 guard                         | 1.1 × A5                                                        |
| Units to gate                     | 30, for a cohort and for each held-back arm                     |
| Main cohorts                      | the fewest carrying 80% of spend                                |
| Decomposition age                 | at most 14 days before the step                                 |
| Ablation guard refusals           | at most 5% of the arm's questions                               |
| Paired timings for a time verdict | ⌈2.8² · sd² ÷ ln(1.1)²⌉, sd from the plan's `time_sd_log_ratio` |
| Bootstrap                         | 10,000 resamples, seed 7                                        |

**The lint.** An error withholds the verdicts it names, or every verdict of its cohort
when it names none. The verdict reads `withheld (<code>)`, its sentence becomes
`No verdict: <message>`, a withheld answer-quality verdict takes its cell with it, and
the command exits 1. A notice withholds nothing. `--check` lints the stored report.json
as well, so a hand edit is named by the rule it breaks.

| Code                         | Rule                                                                                                                                                                                   |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `basis_missing`              | A figure without a measured, estimated or modelled basis.                                                                                                                              |
| `modelled_as_result`         | A modelled figure in a result column, such as a modelled model cost feeding cost-of-pass.                                                                                              |
| `judged_set_small`           | An answer-quality verdict on fewer judged questions than `judged_set_size(J, margin)`.                                                                                                 |
| `margin_off_rule`            | A plan margin outside 7 and 5, or a verdict read at another margin than the plan's.                                                                                                    |
| `trials_off_rule`            | A plan with other than 3 trials, or an arm judged fewer times on a compared question.                                                                                                  |
| `judge_floor`                | No judge J, or one below 0.6: no answer-quality gate runs.                                                                                                                             |
| `time_verdict_basis`         | A time verdict without both time statistics and the p95 bound against A5, the plan's spread, enough paired timings, or a guarded cohort.                                               |
| `listing_mismatch`           | An arm B row or proof on another listing than the plan's for its cohort.                                                                                                               |
| `a5_incomplete`              | A cost or time verdict against an A5 whose plan record lacks a technique without naming it omitted, or whose proof failed.                                                             |
| `first_evidence_definitions` | A time-to-first-evidence comparison whose sides differ in definition, or where a side is a proxy.                                                                                      |
| `tokens_estimated`           | Tokens per question estimated on a side, in the replay or before and after the cutover.                                                                                                |
| `guard_missing`              | A cost verdict without every upper bound the guard reads, a cost verdict for a cohort that is not guarded, or a gated guarded cohort without one.                                      |
| `claim_after_failed_guard`   | Cost sentence 3 or 4 for a cohort whose guard failed.                                                                                                                                  |
| `cutover_without_exception`  | A recorded cutover of a cohort whose guard failed, without an owner exception that carries figures.                                                                                    |
| `decomposition_stale`        | A verdict on a decomposition window that ended more than 14 days before the step.                                                                                                      |
| `no_held_back`               | After a cutover, a gated guarded cohort that can split its traffic without a held-back window, or with an arm of no unit.                                                              |
| `window_change`              | A main or goal cohort's window holding more than one model or prompt version, or recording none.                                                                                       |
| `baseline_missing`           | Cost sentence 3 or 4 without a stored baseline report dated before the step.                                                                                                           |
| `addressable_exceeded`       | Cost sentence 3 with a tokens-per-question cut beyond the addressable share, or with the share not measured.                                                                           |
| `proof_failed`               | A score printed for an arm whose proof failed.                                                                                                                                         |
| `cohort_small`               | Notice: a guarded main or goal cohort, or a held-back arm, under 30 units, reported and not gated.                                                                                     |
| `judge_untrusted`            | Notice: an answer-quality verdict reads `advisory` (no passing trust snapshot of the plan's judge, a circular judge, or gold no person wrote or verified); no saving is claimed on it. |

**Triggers.** Each reads met, not met or not measurable, with its figure:

| Trigger                        | Met when                                                                                            | Floor                                                    |
| ------------------------------ | --------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| dependent-chain share          | Dependent-chain turns are at least 20% of a main cohort's live-query turns.                         | 200 live-query turns                                     |
| selection or multi-hop failure | Selection errors have a lower bound of at least 10%, or multi-hop questions fail at least 15%.      | 250 judged questions; 50 multi-hop for the second        |
| linked multi-hop failure       | Linked multi-hop questions fail at least 15% of the time.                                           | 50 linked multi-hop and 200 single-hop                   |
| semantic-class recall          | Semantic-class recall@10 gains at least 3 points while the identifier class stays non-inferior.     | 300 queries per class                                    |
| batched-query saving           | An arm that batches its queries cuts calls, turns or tokens per question by at least 10% against B. | the paired questions a 10% cut at the arm's spread needs |
| table-default quality          | B with the table format by default is non-inferior to B in answer quality, with a passing proof.    | the judged set and three trials of each question         |

The table-default gate reads B only in the cohorts where the table arm ran and proved. An
advisory verdict reads not measurable, naming why the judge is not trusted, with the
statistical verdict and figure.

**After the cutover.** The fallback rate per integration and week, where a nonzero week
prints a line that reopens that integration's cutover; upstream calls per question, the
per-system calls from the decomposition beside the live legs per question,
deployment-wide; the share of live legs skipped for identity, deployment-wide, where a leg
skipped as another person's source (`skipped:owner`) counts with `skipped:identity`; the
stale-hit rate of a sample of cited hits read again fresh; Loom's background cost per
question; the turn roll-up's estimates, for trend only; and the decomposition before and
after the cutover against the stored baseline report. Each saved count prints the UTC days
its window covers. Live legs per question divide the legs of one window by the
decomposition's questions, so they print only when the two windows cover the same UTC
days, and otherwise read not measured with both windows.

## Decision strata

The decision strata measure decision mining per origin (`meeting`, `chat`, `email`,
`issue`, `document`): whether it finds the decisions an item states, names who made them
and who carries them out, reads their due dates, and joins the items that state one
decision. The public stratum is a committed set of synthetic items with gold decisions,
scored by `bench/decision_strata.py` ([commands](./running.md#decision-strata)); its last
gated result is the [results page](./decision-strata.md). A run uploads the meeting and
document items; the server mines a chat, email or issue thread under its origin only when a
source of that kind reads it from its upstream, so those origins read `not_run`.
`gate --write` writes the origins that passed into `server/core/decision_origins.py` as the
released default origins, and a unit test keeps that list equal to the committed result.

**The public stratum.** `bench/datasets/decision_strata/` holds synthetic meetings, chat,
email and issue threads, and documents of an invented company, written for the stratum,
with more than 110 gold decisions per origin. Each gold decision names its decision maker,
owner and due date where the item states them. Same-decision groups join linked items: a
design document with the meeting that restates or changes its decisions, a meeting with the
chat thread and issue that restate it, a meeting with its follow-up email thread, and a
design document with the chat thread or issue that changes it, so the meeting and document
items a run loads hold at least 30 same-decision item pairs of their own. Every row reads
`unverified` until a person reads it against its item, so no origin passes before people
verify at least 100 of its rows. The dataset's
[README](../../bench/datasets/decision_strata/README.md) holds its people, how the gold was
written and how to verify it. `tests/unit/test_decision_strata_gold.py` checks the set on
every change: its schema, at least 100 gold decisions, 30 that name an owner and 30
same-decision item pairs per origin, and that every item reference and `same_as` pointer
resolves.

**Gold holds references only.** A gold decision names its item and up to eight support
spans, where the item states or confirms the decision. A span counts in the item's own
turns: a 1-based turn and characters `[start, end)` of that turn's text, the whole turn, or
characters of the whole text for an item with no turns. The decision maker and the owner
are spans that name the person (a whole turn means its speaker), the due date is a calendar
date, and `same_as` points at a span of another item of the same set that states the same
decision. The names are read from the item when a report is computed, so no label holds an
item's words. Each row carries its provenance: `unverified`, `person_written` or
`person_verified`, with a pseudonymous `by` key for the last two.

**Matching by quote position.** A mined decision matches a gold decision when one of its
quotes lies in one of the gold decision's support spans. The run places each served quote
by its text in the bench's copy of its item, with whitespace collapsed on both sides, and
never by the served turn number: the server joins consecutive turns of one speaker into
one, so its turn numbers shift. The copy is laid out as the server lays out the file the
run uploads: a meeting's transcript labels each run of one speaker once and joins its turns
with one space, and a document is its text as it is. A quote lands in the turn that holds
its first character, its end clipped to that turn. A quote found nowhere is dropped and
counted as unplaced. Gold decisions that `same_as` joins, which share a set, are one
decision for matching. A mined decision's best candidate is one holding person-verified
gold before one holding only unverified gold, then the one its quotes overlap most, then
the one with the lowest gold reference; best candidates are paired in that order, then by
mined id, and a mined decision whose best candidate another one already holds is a split,
which pairs with nothing else and counts as wrong.

**Only person-verified gold counts.** Gold that no person verified is evidence neither way:
it counts in no recall figure, attribution reads only verified gold, a mined decision whose
quotes state only unverified gold counts in no precision or lineage figure, and an item
whose quotes state only unverified gold joins no item pair. It still joins its `same_as`
group, so a verified decision linked through it keeps its link.

| Figure                   | Hits over n                                                                           | Origin it counts under |
| ------------------------ | ------------------------------------------------------------------------------------- | ---------------------- |
| decision precision       | paired mined decisions over all mined decisions                                       | the mined decision's   |
| decision recall          | paired gold decisions over all gold decisions                                         | the gold item's        |
| decision-maker precision | pairs whose stated maker is the gold maker over pairs with a stated maker             | the mined decision's   |
| owner precision          | the same for the owner                                                                | the mined decision's   |
| owner recall             | pairs whose owner is the gold owner over pairs whose gold names an owner              | the gold item's        |
| due precision            | pairs whose due date is the gold due date over pairs with a due date                  | the mined decision's   |
| lineage precision        | item pairs a mined decision joins that state one gold decision over item pairs joined | each item's            |
| lineage recall           | gold same-decision item pairs one mined decision joins over all such pairs            | each item's            |

A people field or due date whose basis is `self` (the writer named itself) or `asserted`
(stated with no evidence) reads as not stated. Names compare after Unicode normalization,
case folding and dropping punctuation other than `@` and `.`, or by the local part when
exactly one side is an email address.

**The gate.** Each figure prints its 95% Wilson interval. Decision precision passes when
the interval's lower bound is at least 0.85; every other figure compares its point
estimate: decision recall 0.60, decision-maker precision 0.90, owner precision 0.90, owner
recall 0.60, due precision 0.90, lineage precision 0.90 and lineage recall 0.70. An
attribution or lineage precision over no items is not measured (the miner stated no such
value or joined no items). Decision precision over no mined decision fails, since nothing
then shows the miner works on that origin, and so does a recall figure over no gold.
`check --minimum N` checks the dataset's coverage: per origin, all five included, N gold
decisions of any provenance, at least 30 of them naming an owner, and 30 same-decision item
pairs, so both recall figures can be measured on every origin. `check --scored` counts what
a run scores: on each origin a run loads (meeting and document), 100 `person_verified` gold
decisions, 30 of them naming an owner, and 30 same-decision item pairs between items a run
loads, held by verified gold. Gold on an item a run does not load counts in no figure and
still joins its `same_as` group, so a meeting and a document that each restate an issue's
decision are one decision. An origin passes only with at least 100 `person_verified` gold
decisions and every figure passing or not measured; with fewer it reads `unverified`. A run
cut by its timeout, its spend cap, a failed ingest or a failed request reads `broken` and
scores nothing, so a cut never reads as low recall; a review queue that lists no decision by
the timeout reads `broken` the same way. However a run ends, it turns upload mining off. The
run reads the namespace's spend after each upload and every 30 seconds while it waits, so it
can pass the cap by what mining spends between two reads. A run whose server serves a
decision under an origin it did not load, or under another origin than that of the item the
decision was mined from, is `broken` too: precision counts under the served origin, so such
a run would score one origin's decisions under another.

**Why no model grades.** Quote positions answer the question exactly, so a judge would add
cost and its own error without adding information, and would need its own fingerprint and
trust checks ([judge trust](#judge-trust)). Each result records the miner's model; results
of two miner models never compare.

## The citation prior's default

`citation_prior` on `knowledge.search` and `search.query` defaults to 0, which reads no
credit and keeps the served order ([citation prior](../features/knowledge.md#citation-prior)).
A default above 0 is set on a document sweep: a set from `relied_on_set.py --kind document`,
whose gold keys are the source URIs a run credited, swept by `relied_on_sweep.py --op
knowledge.search` at `--top-k 10` with the prior's values as arms, baseline first:

```bash
python bench/relied_on_sweep.py --op knowledge.search \
  --dataset bench/datasets/relied_on_documents/<org>__<namespace>.json \
  --top-k 10 --arms '[{}, {"citation_prior": 0.05}, {"citation_prior": 0.2}]' \
  --out docs/benchmarks/citation-prior-sweep.json
```

Each question's gold document was credited by the run that asked it, and the prior counts
that credit, so on every question the bound favours the prior
([sources of bias](#sources-of-bias)). The set therefore names, per question, the gold
documents a run that did not ask it credited too (`gold_credited_elsewhere`), within the
window the prior reads (`--prior-days`, by default the deployment's
`retention_read_receipts_days`, its stored override included), and the sweep compares each
arm again on those questions, scored against that gold alone (`credited_elsewhere` beside
`gate` in the arm's entry, and `credited_elsewhere_share`, the share of questions it
covers, in the report).

The report is committed as `docs/benchmarks/citation-prior-sweep.json`. A default above 0
needs that report to name `knowledge.search` and `top_k` 10, and to hold an arm at the new
default whose two comparisons, `gate` and `credited_elsewhere`, are not withheld and have a
paired lower bound on hit@10 (`lb_pp`) above 0; `tests/unit/test_citation_prior_default.py`
fails otherwise, and when the two ops' defaults differ. A gold document credited elsewhere
still carries its asking run's credit, so that bound leans toward the prior too, though
less.

## When two numbers compare

All of these must match. If one differs, label the comparison non-comparable.

| Must match                | Why                                                                                         |
| ------------------------- | ------------------------------------------------------------------------------------------- |
| Axis                      | Recall@K and judged accuracy are different metrics                                          |
| Reader and judge          | A stronger reader moves reasoning-heavy categories; a different judge moves labels          |
| Dataset split and slice   | LongMemEval oracle vs S, LoCoMo categories 1–4 vs 1–5, a lane vs the whole file             |
| Search mode               | The unpinned default is `LOOM_MEMORY_SEARCH_DEFAULT_MODE`; another mode is an ablation      |
| Embedder and server build | An embedder swap moves the whole similarity scale; `quality.py`'s `.meta.json` records both |
| Index revision (code)     | `code_intel_qa.py` names the `as_of.commit` that served the answers and the stale count     |
| Crediting                 | A `--credit` run reinforces what it reads                                                   |
| Accuracy denominator      | Leaving abstentions out flatters an arm that abstains more                                  |

**Abstentions.** The judged gate counts an abstention as wrong. `route_replay.py` reports
both: `accuracy` = correct / (correct + wrong), and `accuracy_abstain_wrong` = correct /
(correct + wrong + abstained), the gate's denominator. Errored asks are out of both, and
an abstention on a question that was never to be judged, because judging is off or the
question has no reference, is out of the second as it is out of the gate. Quote the one
the verdict reads, and name it.

**Upper bounds and placebos.** Mined code lanes run against an index that contains every
fix (`fix_in_index` on each ablation task): quote paired deltas, not absolutes. Recall
that does not beat `placebo@5` / `placebo@10` is pool coverage. A tiny set makes the
placebo trivially strong. A set most arms score near the ceiling on cannot separate them;
read per-category results and the stable-only pair.

## Fake providers make scores meaningless

CI runs `LOOM_EMBEDDING_MODEL=fake-ngram-1024` and `LOOM_LLM_PROVIDER=fake`; the stock
`.env` of a checkout and of the released stack embeds with `local` and keeps the fake
LLM. The fake embedder (`server/embedding/fake.py`) hashes character trigrams into
buckets, so similarity tracks spelling, not meaning. The fake LLM
(`server/llm/fake.py`) returns shaped JSON keyed off an anchor phrase, so pipelines run
without extracting anything real. Under them:

- recall measures string overlap between question and stored text;
- extraction benches measure the fake's output, not the prompt;
- the similarity gates use their scalar defaults, because adaptive calibration skips fake
  embedders.

A green gate on fake embeddings is worse than no gate: it reports safety that was never
measured. So `make bench-quality-gate` and `make bench-code-intel` are not in CI
(enforcing them needs a paid provider secret), and CI runs only the pure scoring code
(`pytest bench`) and the gate functions' unit tests (`quality.gate`: the boundary passes,
0/0 fails). Set `LOOM_REQUIRE_REAL_PROVIDERS=true` on a bench server so a fake provider
or a key-less LLM makes `/v1/health` report `degraded` before you spend a run.

## Reproducibility controls

| Control                    | Mechanism                                                                                                                                                                          |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Deterministic resampling   | `paired_bootstrap` and `paired_gate` are deterministic under `seed`; the gate records `resamples` and `seed`                                                                       |
| Deterministic samples      | Sample flags take a seed (`musique.py --seed`, `judge_calibration.py`, mined-lane samples)                                                                                         |
| Recorded server instrument | `quality.py` writes a `.meta.json` with `embedding_model`, `embedding_dim`, `llm_model`, `llm_provider`, `build_commit` from `/v1/health`; `code_intel_qa.py` names `as_of.commit` |
| Pinned scope               | Search harnesses send `namespace_scope: "this"`, so rows from other readable namespaces never enter the window. Ad-hoc probes must too                                             |
| Evaluation reads           | `measurement_fields()` sends `auto_touch: false` / `reinforce: false`; `--credit` opts in; on a namespace read before, pass `reinforcement_weight: 0` or use fresh rows            |
| Fresh namespaces           | One throwaway namespace per item or conversation, erased at the end                                                                                                                |
| Warm-up                    | `search_latency.py --warm 1` discards the first call per query, so embedding-cache misses do not count as retrieval                                                                |
| Token lifetime             | Mint a token that outlives the run ([running](./running.md))                                                                                                                       |

### Bench namespaces

Harnesses that seed data create throwaway namespaces (`lme-…`, `locomo-…`, `mab-…`,
`qabench-…`; new harnesses use `bench-`). `bench/bench_namespaces.py`:

- registers each before its first write with `traffic_class = "bench"`, `kind = "bench"`
  and `capture_generation_io = True` (default);
- runs the work inside `erase_on_exit`, which erases the minted names, at most 50 per
  `erasure.request`, when the run ends, fails or is interrupted, so no request waits on
  more than 50 namespaces. The body sets `external: false`, so no external backend is
  touched;
- with `--keep-namespaces`, keeps them for a later re-score (`--namespaces-json`) and
  registers them `kind = "memory"` so the idle collector leaves them.

`namespace.register` gives `kind = "bench"` to a new name only, so a harness mints a name
for each throwaway namespace; a registration with `kind = "bench"` that names a namespace
registered under another kind, or a name outside the bench prefixes that already holds
rows, answers 422, which `register_bench_namespace` logs and
answers as `False`; the harness decides whether its run goes on.

Erasure needs an org-admin token. `bench/raw_sessions.py` instead erases each namespace
with an erasure of its own (scope `namespace`), which admin on that namespace may request.
On a refusal the harness logs the `loom namespaces-gc` command. The `namespace_gc` worker
purges idle `kind = bench` namespaces after `LOOM_NAMESPACE_GC_IDLE_HOURS`, and minted
names start with a prefix in `LOOM_NAMESPACE_BENCH_PREFIXES`, so aborted runs are found
too.

### HTTP policy

Harnesses post through `bench/_http.py` (`post` / `apost` return the response,
`post_json` / `apost_json` the body):

| Response                                      | Policy                                                                                                         |
| --------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| 429                                           | waits out `Retry-After` (1 s when absent, clamped to 0.2–60 s) and retries; a wait does not use the 5xx budget |
| 5xx                                           | retried with a `0.5 × 2^n` s backoff until `attempts` requests have been sent                                  |
| any other status ≥ 400, or the last 429 / 5xx | raises `httpx.HTTPStatusError` with the start of the body                                                      |
| transport error                               | propagates; a harness that rides out a restart keeps its own loop                                              |

`post`, `apost`, `post_json` and `apost_json` take `headers`, sent with the request. The
bearer header comes from `token` alone: a key that is `authorization` in any letter case
raises `ValueError`.

## Sources of bias

| Source                   | Effect                                                                                       | Mitigation in the code                                                                                                                  |
| ------------------------ | -------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Author-written sets      | The people tuning the system wrote the synthetic set and chose its threshold on it           | Keep it a smoke gate; decide rankings on public or use-labelled sets                                                                    |
| Lenient substring gold   | A verbose excerpt can contain a gold word by accident                                        | MRR, rank@1 and precision@K beside recall                                                                                               |
| Upper-bound code lanes   | The index already contains every fix                                                         | Header warnings, `fix_in_index`; quote paired deltas only                                                                               |
| Model-authored gold      | The third-party code-search labels were written and checked by models                        | `secondary` paths never credited; paired reading only                                                                                   |
| Labels by use            | A relied-on set contains only what the current ranking surfaced                              | Paired sweep on the bootstrap bound; one source among several                                                                           |
| Judge leniency           | An LLM judge passes topical-but-wrong answers at some rate                                   | `judge_calibration.py` TPR/FPR, `--second-judge-model`                                                                                  |
| Judge and reader drift   | A provider revision behind a pinned name changes labels                                      | Pinned snapshots where the dataset names one; run both arms together                                                                    |
| Self-reinforcement       | Crediting reads reinforce what the next pass ranks                                           | Evaluation reads by default                                                                                                             |
| Labels that are credits  | A document set's gold was credited by its own run, and the citation prior counts that credit | The prior's default also needs its paired bound above 0 on the gold a run that did not ask the question credited                        |
| Excluded errors          | If failures cluster on hard items, the ratio rises                                           | Error counts printed; the gate prints the excluded count and withholds above `--gate-failure-limit`; `quality.py` aborts on any failure |
| Leakage in agent benches | An agent finds the fix through the network or git history                                    | The ablation's exclusion ledger drops such cells, fail-closed                                                                           |
| Saturation               | Categories most systems ace cannot rank arms                                                 | Per-category results; the stable-only pair                                                                                              |
| Harness parity           | External testbeds wrap every query in their own template for every method                    | The adapters keep that parity                                                                                                           |

## Source entry points

- `bench/_gate.py`: `paired_gate`, `RunHealth`, `WithheldResult`, `printed_lines`,
  `verdict_for`, `majority_label`, `flip_rate`, `JudgeCalibration`,
  `measurement_fields`, `add_gate_arguments`.
- `bench/bootstrap.py`: `paired_bootstrap`, `cluster_of_path`, `paired_sign_flip`,
  `t_interval`, `two_sample_cluster_bootstrap`, `welch_t_interval`.
- `bench/raw_sessions.py`: `analyse`, `stage_check`, `decide`, `DECISION_RULES`.
- `bench/judge_calibration.py`: `build_probes`.
- `bench/judge_configs.py`: `REGISTRY`, `NOT_A_JUDGE`, `config_of`, `fingerprint_of`;
  `server/observability/judge_trust.py`: `JudgeConfig`, `fingerprint`.
- `bench/bench_namespaces.py`: `register_body`, `erase_on_exit`, `erase_on_exit_sync`.
- `bench/failure_taxonomy.py`: `classify_answer_failure`.
- `bench/answer_scoring.py`: `token_f1`, `bleu1`, `rouge_l`, `cohen_kappa`.
- `bench/agent_command.py`: `build_request`, `parse_reply`, `child_environment`,
  `run_command` ([run an agent as a command](./running.md#run-an-agent-as-a-command)).
- Tests: `tests/unit/test_bench_gate.py`, `test_bench_run_health_harnesses.py`,
  `test_bench_bootstrap.py`, `test_bench_judge_calibration.py`,
  `test_bench_namespaces.py`, `test_bench_failure_taxonomy.py`,
  `test_answer_scoring.py`, `test_bench_gate_help_renders.py`,
  `test_bench_agent_command.py`, `test_bench_raw_sessions.py`,
  `test_bench_make_target.py`.

## Related

- [Running](./running.md) and [results](./results.md).
- [Retrieval and ranking](../concepts/retrieval-and-ranking.md): what moves a ranking.
