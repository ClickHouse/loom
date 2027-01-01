# Benchmarks

Each harness measures a distinct signal and runs standalone — no shared
fixtures, no test runner. Every script's module docstring is its manual: the
protocol, the flags and a run command. This file is the inventory and the
short rules for reading a number; [docs/benchmarks/](../docs/benchmarks/overview.md)
documents the suite: what it measures, the method, datasets, running, committed
results, interpretation and limitations.

The unit and integration checks every change runs are in
[`CONTRIBUTING.md`](../CONTRIBUTING.md); this page covers the harnesses that measure quality.

Run a harness from the repository root with the root first on `PYTHONPATH`:

```sh
PYTHONPATH=$PWD .venv/bin/python bench/<harness>.py ...
```

`python bench/x.py` puts `bench/` on `sys.path`, not the root, so the
`bench.*` and `server.*` imports resolve through whatever else is on the path.
With another checkout's virtualenv, whose editable install adds that checkout,
the harness silently runs that checkout's code. The `make bench-*` targets set
`PYTHONPATH` this way (`BENCH_PYTHON` in the Makefile). A shared HTTP helper
lives in `bench/_http.py`: one JSON POST policy (Bearer token, 429 waits for
`Retry-After`, bounded 5xx retries, errors that carry the start of the response
body).

## Metric comparison hygiene

The full method is [docs/benchmarks/methodology.md](../docs/benchmarks/methodology.md);
how to read a number is [docs/benchmarks/methodology.md](../docs/benchmarks/methodology.md).
The rules every quoted number follows:

- **Recall@K and answer accuracy are different axes.** Never put them in the same
  comparison; the harnesses label them separately.
- **Same reader and judge, or no comparison.** A QA-accuracy delta only means
  something when both numbers came from the same reader and judge. F1 / BLEU-1 /
  ROUGE-L are computed on the simplified answer and never stand in for the judge.
- **Pin the search mode** and say which one you quote.

## Reading a result

- **Run health.** `bench/_gate.py` checks every paired comparison before it reads a
  verdict. An arm with an item that has no result, or with more broken runs than
  `--gate-failure-limit` allows, gives `withheld` and no accuracy or delta. Otherwise
  the items a failed ingest, a build that wrote no memory, or a failed request or judge
  call left unusable leave both arms, and the excluded count prints with the result.
- **The null band.** Two identical single-trial runs of a judged bench differ by
  ±3–4 points on ~160 questions; `bench/_gate.py` (`--repeats`, the paired bootstrap
  in `bench/bootstrap.py`, `--judge-calibration`) decides pass / fail / unresolved
  for a comparison that passes run health.
- **A bench read is an evaluation read.** Harnesses send `auto_touch: false` and
  `reinforce: false` (`measurement_fields()` in `_gate.py`) unless `--credit`.
- **Bench namespaces are throwaway** (`bench/bench_namespaces.py`, `erase_on_exit`):
  erased when the run ends, 50 per purging `erasure.request`.
- **Re-baseline after an embedder change**: a new embedder moves the distance
  distribution, so recorded thresholds no longer apply.
- **Small slices are noisy.** On the 36-question conceptual slice of
  `code_intel_qa.py`, deltas under 3 points are noise; read the bootstrap lower bound.

## Recall and answer accuracy

How well Loom surfaces the right memory for a question, and whether the answer
built from it is right.

- **`longmemeval.py`** — LongMemEval (500 questions; `-S` by default, the
  oracle split via `--dataset`). Recall@K and LLM-judge answer accuracy under
  a pinned reader and judge (`BENCH_READER_MODEL` / `BENCH_JUDGE_MODEL`,
  `OPENAI_BASE_URL` for a gateway). `--top-k-sweep` answers every item at
  several k on one ingest; `--answerer loom-ask` grades loom's own
  `memory.ask` instead of the pinned reader, and `--ask-arms` compares
  `memory.ask` configurations on the same ingest with a paired bootstrap.
  `--evidence-position` / `--context-scale` apply the robustness variants of
  `lme_variants.py`; `--stale-check` labels wrong knowledge-update answers
  that returned the superseded value. `--answerer agent` answers with one
  bounded agent loop per arm over extracted memory, raw sessions, both, or the
  plugin's shipped surface (`--agent-arms`; `--listing-ab` adds the shipped arm
  with `conversation.search` in its listing). `make bench-raw-vs-extracted`
  runs the staged study, and
  `python -m bench.raw_sessions stage-check|decide|blind-score` reads its
  records. Its numbers are internal
  ([running](../docs/benchmarks/running.md#raw-sessions-vs-extracted-memory)).
- **`lme_rescore.py`** — lexical columns for an existing hypotheses file, no
  ingest, no reader, no judge.
- **`lme_diagnose.py`** — failure-mode dump for `longmemeval.py` misses, each
  labelled with a failure stage (`bench/failure_taxonomy.py`).
- **`matrix.py`** — sweep search mode × rerank × pool width on LongMemEval
  (`make bench-matrix`).
- **`locomo_qa.py`** — LoCoMo question-answering accuracy (10 conversations,
  1,986 questions, five categories). One namespace per conversation, one
  `memory.set_from_messages` per session in session-date order. Reader
  `gpt-4.1-mini` and judge `gpt-4.1` are pinned; `--reader ask` scores
  `memory.ask`, `--reader-prompt loom` hands the external reader the server's
  `reader_block`. Prints `overall_comparable` (categories 1–4, the published
  column) and `overall_all` (adversarial scored as abstain), evidence-span and
  evidence-distance buckets, plane mix, abstention both ways, deployment
  columns (latency, footprint, construction time) and, with
  `--second-judge-model`, judge agreement and Cohen's kappa. `--policy`
  compares write-policy arms with per-operation provenance. Dataset:
  `snap-research/locomo` `data/locomo10.json` in the gitignored
  `bench/datasets/`.
- **`evidence_alignment.py`** — within-query AUC of rank against gold
  evidence, and gold-session recall@k, on LoCoMo.
- **`k_curve.py`** — gold-evidence recall and context size by top_k, LLM-free.
- **`plane_precision.py`** — per retrieval plane, how many hits come from the
  gold evidence sessions.
- **`chunk_granularity.py`** — which raw-chunk unit (turns, characters,
  session, topic segment) finds the evidence.
- **`judge_calibration.py`** — the LoCoMo judge's TPR / FPR on answers of
  known truth, or the LongMemEval judge's with `--harness longmemeval`, for
  `--judge-calibration`. `--mode snapshot` measures one judge fingerprint
  against people's labels and writes the trust snapshot `--trust-snapshot`
  reads. `--mode thresholds` chooses the claim verifier's abstention
  thresholds on labelled answers at a recorded risk level.
- **`claim_verifier.py`** — judges answers claim by claim: a grounding checker,
  when the spec names one, verifies the claims it supports first, and a blind
  verifier decides the rest with `loom_search`, `loom_fetch` and `loom_query`
  alone, each decision standing only on an excerpt of a result it read. Below
  its threshold the verifier passes a claim to a second model family when the
  spec names one; a claim no tier decides is undecided. `run` (paid) writes
  the judgments, `gate` compares two arms (`--by cohort` adds each cohort's
  gate, reporting a cohort under 30 items), `answers` writes a
  `read_surface.py` run's answers as its input, and `toolset` prints the
  digest a judge spec pins
  ([methodology](../docs/benchmarks/methodology.md#claim-verifier)).
- **`memoryagentbench.py`** — MemoryAgentBench: accurate retrieval,
  test-time learning, long-range understanding and conflict resolution under
  the incremental protocol. `--memorize knowledge|extract`,
  `--answer reader|ask`; scores per competency next to build time, query time
  and reader tokens. `fact_consolidation.py` is its FactConsolidation task as
  a bi-temporal regression.
- **`membench.py`** — MemBench: participation and observation scenarios,
  factual and reflective levels, multiple-choice accuracy, evidence recall and
  precision, read/write seconds, and a capacity curve under `--noise K`.
- **`beam.py`** — BEAM: ten memory abilities on 128K–10M-token chats, graded
  with BEAM's rubric judge plus its event-ordering metric. `--fetch` pulls
  chats; `--dry` runs with no network. `--answerer agent` runs the
  raw-sessions-versus-extracted agent study on the same chats.
- **`record_claude_code_request.py`** — records what Claude Code sends with
  the Loom plugin (its tool search, hook context, request headers and rendered
  tool results) against two local stubs, so no request leaves the machine.
  Its output, `fixtures/claude_code_request.json`, is what the shipped arms of
  `raw_sessions.py` replay.
- **`musique.py`** — MuSiQue-Ans multi-hop QA (200-question sample):
  supporting-paragraph recall@k reported separately from fixed-reader EM/F1.
- **`msc_dmr.py`** — Multi-Session Chat deep-memory retrieval, the public
  bench with a built-in summary-only control: `ask`, `search`, `digest`,
  `search_recall`, `search_reader` arms.
- **`knowledge_retrieval.py`** — `knowledge.search` on a small synthetic
  document corpus (`bench/fixtures/knowledge_retrieval/`): recall@1/5/10, MRR,
  nDCG@10 and all-gold recall per query kind (shared section layouts, error
  codes, paraphrases, old and current policy versions, multi-document
  questions), and the top-hit similarity on answerable and unanswerable
  queries; `--param KEY=VALUE` sets one ranking knob of the search
  (`SEARCH_FIELDS` in the harness); depth, scope, filters, order and reply
  shape are refused. `--compare` pairs `--out` reports offline: a treatment's passes against a
  baseline, with the bootstrap interval over the fixture's clusters. `--op search.query`
  scores the knowledge section of `search.query` instead, under its similarity floor and
  its defaults (`QUERY_FIELDS` in the harness names its knobs), and records the
  deployment's default reranker in `settings`.
- **`baseline_replay.py`** — the parity replay: a baseline search system's
  recorded queries replayed through `knowledge.get` and `knowledge.search` at
  each query's recorded time, or with `--op search.query` through the knowledge
  section of `search.query` at the present time, which measures that op's
  defaults, under viewer tokens: coverage of the documents it
  ranked, recall@k, overlap@k and rank-biased overlap per principal and query
  class, identifier misses and decoys, and reach loss against a reference
  token, judged against fixed thresholds (exit 1 on a failing gate). Reads
  only, with no ClickHouse access and no model call, except that under
  `--op search.query` the server's default reranker ranks each search, which
  may call a model, and that `--judge` asks for the judged phase
  (`baseline_judged.py`, paid): a judge grades the pooled results of both
  systems, people grade a seeded sample of its grades, and graded nDCG@k and
  recall@k per class go through the bench gate, with an order-swapped pairwise
  comparison under `--pairwise`
  ([running](../docs/benchmarks/running.md#parity-replay)).
- **`bot_parity_replay.py`** — a headless bot's parity: a recorded question set
  asked through `assistant.ask` as a person, as a bot on its own token and as the bot's
  delegation token for that person, with the mean overlap of the documents each pair's
  answers cite, and a failure for any bot answer that cites a namespace outside the
  token's roles (`/v1/whoami`). Three model calls a question.
- **`beir_knowledge.py`** — BEIR passage retrieval through `knowledge.search`:
  nDCG@10, recall@10/100 and MRR@10 against the dataset's graded judgements;
  `--fetch` pulls one small dataset (checked against its published MD5) into
  `bench/datasets/beir/`; `--param KEY=VALUE` sets a ranking knob as for
  `knowledge_retrieval.py`, except section collapse; `--op search.query` as there.
  `--prefix-dims DIMS`, on this harness and on `knowledge_retrieval.py`, asks no server:
  `prefix_dims.py` ranks the corpus's windows by an exact scan at the embedder's full
  width and at its renormalised DIMS-prefix, writes both reports and judges the prefix as
  `retrieval_gate.py --arm-field dims` does. It embeds the corpus once and keeps the
  vectors under `bench/datasets/vectors/`.
  `--sign-codes DIMS` reads the same vectors and runs `sign_codes.py`: whether the int8
  vectors of record and their sign codes keep the exact scan's top 10.
- **`retrieval_gate.py`** — the paired verdict on a document-search ranking
  change: two `--out` reports of `knowledge_retrieval.py` or `beir_knowledge.py`,
  one measurement that differs in one arm (`--arm-field`, a request knob both reports
  carry in `params`, or `--arm-setting`, a runtime setting each run recorded with
  `--setting`), judged per query class on nDCG@10 at a -3-point non-inferiority
  margin. A class under 300 queries is `unresolved`; exit 0 only when every class
  passes. Offline: it reads the two files.
- **`window_classes.py`** — the default window of each content class: nDCG@10
  and recall@10 of `knowledge.search` at each token size on a candidate server
  against the character windows of a server of the release before token windows,
  a non-inferiority gate at -3 points, the best passing size per class, and the
  length of `loom_search` replies at the chosen sizes; `export-replay` writes the
  replay set from a parity recording
  ([running](../docs/benchmarks/running.md#windows-per-content-class)).
- **`narrativeqa.py`** — NarrativeQA through the knowledge plane:
  long-document QA with F1 / ROUGE-L, build time and tokens per question.
- **`time_dialog.py`** — Time-Dialog temporal reasoning over multi-session
  dialogues, with the published scoring ported.
- **`personamem.py`** — PersonaMem-v2: memories, memories + rendered profile,
  profile alone, under a fixed reader.
- **`perltqa.py`** — PerLTQA: per-character memory banks, anchor reproduction,
  reference recall and an optional correctness judge.
- **`pi_llm.py`** — proactive interference: an attribute updated n times,
  then asked for its value; reports the stale-retrieval rate. `--kinds` adds
  a question that needs two facts (the project's owning team, then the latest
  update) and both questions as of the day of an earlier update. Every
  question is asked right after the last write and again once
  `memory.statuses` reads the earlier rows as retired; `--gate`
  pairs one-fact with two-fact questions inside an episode in each of the two
  arms, and the exit code follows the settled arm's verdict (0 pass, 1 fail,
  3 unresolved or withheld); `--out` writes
  every answer; `--dry` checks the scorer offline. `make bench-revision` runs
  it with `fama_forgetting.py`, `forget_switch_eval.py` and the supersession
  audit on the one generated corpus.
- **`dialogue_consistency.py`** — a dialogue run autoregressively through
  `memory.ask`, each turn graded by an entailment judge
  (`bench/rubrics/entailment.md`); consistency by turn index.
- **`retrieval_recall.py`** — ranking regression gate over a corpus that
  **already exists**; seeds nothing. Recall@k, MRR, rank@1 and
  `best_cos_rank`, overall and per query kind; `--min-recall` / `--min-mrr` /
  `--min-recall-kind` gate; `--param KEY=VALUE` overrides any `memory.search`
  field, and `--op search.query` scores `search.query`. Request failures are
  excluded from the ratios, never counted as misses. `served_status_fixture.py` seeds the committed
  corpus it replays a ranking-neutral change over (`bench/fixtures/served_status/`).
- **`relied_on_set.py`** / **`relied_on_sweep.py`** — a relevance set labelled
  by what agents actually relied on (search traces joined to usage events),
  and every ranking arm swept against it on the paired bootstrap bound, overall
  and per query kind; `--compare-runs` gates two saved sweeps, before and after
  a setting change.
- **`hard_distractors.py`** — near-copies of the gold that differ in the one
  fact that matters: recall, MRR, intrusion and cite score before and after.
- **`memory_degradation.py`** — recall under noise: 60 facts of one repository while
  labelled noise grows to 80 percent of the rows (an undecided idea, an instruction for
  one session, a rule of another repository, advice shown often and never used). Reads
  `memory.search`, and what the coding plugin's prompt hook would print, by the plugin's
  own code (`recall_body.mjs`, needs Node). Gates the facts among the first three and the
  prompts that show another repository's rule. With 12 replaced decisions it gates the marks
  too: on the notes they made outdated, and on no newer or confirmed one. `--small` runs in
  CI. No model beyond the embedder ([tiers](../docs/benchmarks/methodology.md#noise-tiers)).
- **`plane_ablation.py`** — the same questions under `execution_planes` masks:
  which retrieval planes earn their keep.
- **`retrieval_determinism.py`** — is `memory.search` a function of its
  inputs? Same questions N times, nothing written in between.
- **`quality.py`** — self-seeding recall@K by substring match, no judge cost;
  the release gate below.
- **`extraction_eval.py`** / **`graph_eval.py`** — frozen extraction and
  triple-extraction regressions (`make bench-algorithm-gate`).
- **`names_replaced.py`** — which notes a replaced decision marks, scored on a
  labelled set with no server and no model
  ([how to run it](../docs/benchmarks/running.md#names-a-replaced-decision-was-about)).
- **`capture_precision.py`** — what a coding-session capture stores, scored
  without a judge: hand-written sessions go through the Claude Code plugin's
  own body builder (`capture_body.mjs`) to `memory.set_from_messages`
  (`make bench-capture-precision`; see [Capture precision](#capture-precision)).
- **`local_relation_extraction.py`** — entity and relation extraction on a
  labeled corpus of service ownership and dependency notes, per extractor:
  precision, recall, span accuracy, wrong-direction relations, coverage,
  throughput, cold start and peak memory; each arm in its own process. The
  Loom arms write through a running server and `--check-retire` checks that
  revising, deleting and erasing a note retires its relations.
  `--typed --arms loom-extract,loom-typed,loom-typed-aa` runs the typed corpus:
  loom-typed against loom-extract and an A/A partner, typed precision, recall
  and F1, null precision, edge and span F1 beside no-model baselines, each
  run's treatment proof and health, and the paired-bound
  decision on whether typing entities ships. `--typed --check-drafts` measures
  whether `namespace.tune` drafts recover the types. `--rescore` recomputes a run file's
  scores and typed summary, a retirement file's verdicts or a drafts file's
  scores from the raw output it stores, against the dataset the file names,
  with no model and no server.
- **`retention_curve.py`** / **`entity_drift.py`** — do seeded facts survive N
  periods of unrelated writes; how far an entity's summary moves between
  versions.
- **`okf_roundtrip.py`** — export a namespace as an OKF bundle, import it into
  a fresh namespace, and measure what was lost.
- **`forget_switch_eval.py`** — forget / switch / correction cases
  through `set_from_messages`; `--corpus-episodes N` appends one switch case
  per episode of `pi_llm.py`'s corpus.

External harnesses with loom plugged in live in their own folders:
`memoryarena/` (MemoryArena's gym; see its README) and `memorydata/`
(the MemoryData testbed; see its README).

- **`cross_tool_validate.py`** — 6-query cross-tool check. Writes as
  `agent='claude-desktop'`, reads as `agent='cursor'` through MCP: memory
  follows the user across tools. Mints its tokens with the checkout's signing
  key, so it needs an explicit `--base-url`; exits 1 under 80% top-3 recall.
- **`nested_kv.py`** — nested key-value lookup: where loom's multi-hop cliff
  is on identifiers that carry no semantics (`ask`, `search_k`, `chain`,
  `recall_chain` arms).
- **`memory_integrity.py`** — write-side quality: Memory Integrity (gold
  evidence turns cited by at least one memory) and False Memory Rate (a judge
  over each memory against its source turns), via `memory.evidence`.
  `--digests` audits session digests, `--derived-only` audits derived rows,
  and every day-precise relative date is checked against the server's
  resolver by arithmetic.
- **`supersession_audit.py`** — what each supersession did to the fact
  (restates, extends, corrects, …), from `loom.memory_versions`.
  `--namespace` repeats; `pi_llm.py --audit-out` runs it on a run's
  namespaces before they are erased. Rates are null when no key was rewritten.
- **`conflict_resolver_long_session.py`** — one user's twelve sessions in a
  `newest_wins` namespace, against a server with the conflict resolver on and
  one with it off: the share of changing attributes left with one live value,
  stale top hits, false retirements and flags, and the resolver's calls, cost
  and drain time. The scenario and its ground truth are
  `conflict_resolver_scenario.py`.
- **`fama_forgetting.py`**, **`mutation_sequence.py`**,
  **`temporal_assertions.py`** — bi-temporal invariants: a closed validity
  interval `[valid_from, valid_to)` is never surfaced at or after its close
  and stays queryable inside it.
  `fama_forgetting.py --episodes N` checks the first two updates of N
  episodes of `pi_llm.py`'s corpus.
- **`temporal_adr_e2e.py`** — two decision records, one ending where the other
  begins, written in two ingestions and read on the memory and facts planes at
  the handoff instant, with `known_as_of` between the ingestions, and back to
  their source commits. Deterministic, no LLM. Its pure scenario is
  `temporal_adr_scenario.py`; `docs/benchmarks/running.md` has the run guide.
- **`stale_memory.py`** — STALE: does an answer notice that a later event made
  a fact untrue, asked three ways for two types of change, under the
  benchmark's own judge. `--control` asks again with the old fact still true
  and reports `doubted_valid`, the share of answers that doubt it.
  `--answer ask|search`, `--sessions evidence|full`; `--max-usd` caps a paid
  run and `--dry` runs with no network. `--second-url` asks a second server
  about the same stored sessions and `--again` asks one about those an earlier
  run kept; both report the paired counts. `--later-session` gives the control
  a later memory that does not contradict the fact.

## Agents, operations and cost

- **`sdk_issue_resolution.py`** — paired issue-resolution agent with identical local
  tools and instructions, an optional Loom Python SDK code binding, and separate
  external patch grading. [Protocol and artifact schema](../docs/benchmarks/sdk-issue-resolution.md).

- **`issue_fix_long/preregistration.txt`** — what a paired long-task issue-fix comparison
  (a coding agent with the Loom plugin against the same agent without it) fixed before any
  session ran: tasks, arms, server settings, measures and decision rule. Committed byte for
  byte; its last line is the SHA-256 of the full text published with the results. The sentences
  of it that its last check found wrong are corrected in `issue_fix_long/preregistration-errata.txt`.
  `issue_fix_long/preregistration-full.txt` is the full text with the prediction made before the
  run, `issue_fix_long/tasks.json` the task list, and `issue_fix_long/read.py` prints every
  figure and verdict from `results/issue_fix_long_sessions.tsv`.
  `results/issue_fix_long_hook_text.tsv` counts what the plugin's hooks put into each session.
  `results/issue_fix_long.txt` is the result as the run's own reader printed it.
  `issue_fix_long/by_task.py` prints these 23 tasks one by one (a session's dollars and seconds,
  by arm) from that rows file or from the timeline benchmark's.
  `issue_fix_long/run.py` runs a session of either arm on one of the tasks in a container (the
  `Dockerfile` and `manual.yaml` beside it) and adds its row to a sessions file of the same
  format; a session spends model money, and `--dry-run` spends none.
  [Protocol](../docs/benchmarks/issue-fix-long.md).
- **`issue_fix_timeline/preregistration.txt`** — what a paired issue-fix comparison over repository
  timelines fixed before its first session: 153 real issues of eight repositories, worked through
  in each repository in the order of their base commits, with one memory namespace a repository;
  the rules and the predictions. `issue_fix_timeline/tasks.json` is the task list, and
  `issue_fix_timeline/preregistration-errata.txt` corrects sentences of the text and states where
  the run applies a rule more weakly or more narrowly than the text reads, or adds to it.
  `issue_fix_timeline/read.py` prints every figure and verdict from
  `results/issue_fix_timeline_sessions.tsv`; its bytes are the ones whose SHA-256 the errata names.
  `results/issue_fix_timeline_hook_text.tsv` counts what the plugin's hooks handed each Loom
  session and when its hand-over was stored. `results/issue_fix_timeline.txt` is the result as the
  run's own reader printed it, and `results/issue_fix_timeline_settings.txt` the server settings
  off their defaults as the run printed them before its first session. [Protocol](../docs/benchmarks/issue-fix-timeline.md).

- **`session_steps/run.py`** — what a coding session of five turns on two bugs of one
  repository costs for each resolved session: no plugin, a released plugin, this checkout's
  with recall on a change of topic and after a failed command, and the same with prose about
  gardening in place of every recalled text. `session_steps/tasks.json` lists the pairs of bugs
  and the notes a session's memory starts with, `qualify` checks that the hidden tests decide a
  pair, and `session_steps/preregistration.txt` fixes the comparison before a paid run. One more
  record there asks three questions about a decision that was replaced, each in a session of one
  prompt: what the agent says, whether it objects, and what it writes. Only
  `session` spends model money; `--fake` runs all four arms on made-up repositories with a
  scripted model, which CI does. [How to run it](../docs/benchmarks/running.md#sessions-of-five-turns).
- **`op_planning.py`** — did the agent pick the right loom operation (tool,
  required args, literal args, no extras), and does the gold plan leave the
  store in the right state? Tasks in `fixtures/op_planning_tasks.jsonl`, or
  the public Text2Mem set via `text2mem_convert.py`. `--profile plugin` scores
  the plugin's listing, `--with-tool OP` appends one op's listed descriptor,
  and `--dry` prints the listing and the tasks with no model call.
- **`op_trajectories.py`** — create / read / update / delete mix per task,
  from `agent_events`, grouped by run, session or pause.
- **`route_replay.py`** — freeze `memory.search` once, then replay the
  synthesis tier offline: strong, cheap and cascade arms, priced and graded
  against a reference.
- **`skill_eval.py`** — the memory guidance is graded by the namespace it
  produces: an agent runs a scripted investigation with the skill loaded and
  `namespace.audit` grades what it left behind (tasks in `skill_eval/tasks/`).
  Its question tasks grade where a Codex agent asks a person, from the
  session's calls and reply (`--codex-mode exec` or `app-server`).
- **`procedure_replay.py`**, **`procedure_match_axes.py`**,
  **`procedure_explore_readout.py`** — the procedure plane: trace replay with
  the utility term, two-axis matching on real embeddings, and what showing a
  procedure did to a run.
- **`lesson_grade_attribution.py`** — do the lessons a run relied on go with
  graded passes?
- **`ask_cost_rollup.py`** — what a `memory.ask` outcome costs per consumer
  per day, joined to the `used` / `evidence` events.
- **`assistant_cache_replay.py`** — what prompt caching saves the answer loop on the
  `anthropic` and `bedrock` routes: 20 questions over a synthetic corpus
  (`fixtures/assistant_cache_replay/`) asked through `assistant.ask` with
  `assistant_prompt_cache` off, then on, priced from `cost.summary`, with each answer's
  support and verified refs checked against its golden answer. `--pair` also reads from
  the ledger that a question after a greeting reads the prefix the greeting cached.
  Spends model money and changes two live settings while it runs, caching and its
  lifetime (pinned to `5m`), putting both back at its end.
- **`assistant_corpus.py`** — whether an answer in a namespace with documents cites the
  document an identifier names and none whose identifier only contains it: `build`
  writes a target, a case variant and two decoys for each of 30 identifiers
  (`fixtures/assistant_corpus/`), `run --set identifiers` asks each question through
  `assistant.ask` and judges its citations, and `clean` deletes the documents.
  `run --set time_scoped --source <name>` asks 20 questions about a relative time, some
  about the named source, and passes a line when one of the answer's `searched` entries
  names its sources and the window relative to the moment it was asked, each bound
  within an hour (18 of 20 pass by default). It needs a namespace whose catalogue holds a
  document source, else it stops with `withheld`, and reads each answer's ledger row
  through ClickHouse (`--ch-url`) to withhold a line whose answer ran outside corpus
  mode. `run --set aggregates` asks 20 count questions and passes a line when a counting
  call of the answer answered (from the ledger) and, where a statement the answer cites
  read a document set that was cut, the answer gives the count as a lower bound; its
  `cut_set` questions reach that cut only on a namespace where more documents hold their
  word than a document set holds (`LOOM_INSIGHTS_DOC_SET_MAX_DOCUMENTS`). It stops with
  `withheld` when the instructions or the namespace's guide hold a SQL statement to copy.
  `run --set unanswerable` asks 20 questions no source answers and passes an answer that
  holds the corpus abstention ("The indexed sources do not answer this.") with support
  `none`. Both pass on 18 of 20 by default. The sources answer every question of the
  other three sets, so each of them also fails when more than `--max-false-abstention`
  of its answers abstain (10% by default). Spends model money.
- **`session_ab.py`** — cost per session on a consumer's own traffic, paired
  by PR / issue, from the agent's invocation ledger. `--metric` reads a series
  ledger instead (the Harbor corrections study): per-arm means, the paired
  delta, the normalized gain and, for the correction counts, one verdict per arm.
- **`trace_decompose.py`** — what an agent's reads cost, from its exported
  OpenTelemetry GenAI spans, with no server and no credential: per cohort, tokens per
  question split into tool definitions, system, history and tool results, priced at
  each share's cache rate; calls and turns; time to answer with parallel tool batches on
  the critical path; time to first evidence against a citation map; failed or retried
  reads from a query log; and, after a cutover, the fallback rate per integration and
  week. `--selftest` runs it on `fixtures/spans/`.
  [Guide](../docs/guides/measure-agent-read-cost.md).
- **`read_surface.py`** — Loom's read tools against a cohort's per-system tools:
  `plan` pins the replay (items and strata, the frozen hold-out, arms, the margin, the
  judge, the budget, and per cohort the hash of every listing and recording it reads),
  `check` refuses a plan the checkout or its inputs no longer match, before any model
  call, and `run` replays it: per-system tools from their recordings, Loom over MCP with
  each call's prompt and tool-call ids, a proof per arm from its requests, calls and
  ledger rows before any number prints, then labels and rows in a run folder (dry
  unless `--paid`). Synthetic inputs in `fixtures/read_surface/`
  ([method](../docs/benchmarks/methodology.md#read-surface-against-per-system-tools)).
- **`goal_report.py`** — the measured-goal report from stored records alone: a manifest
  pins the decomposition, a `read_surface.py` run folder and the held-back window by
  sha256, and the command writes `report.md` and `report.json` with each measure's paired
  interval, the cost and time verdicts, the triggers and the lint that withholds a verdict
  outside the decision rule. `--check` regenerates the report byte for byte and fails on
  any difference. Synthetic records in `fixtures/goal_report/`
  ([method](../docs/benchmarks/methodology.md#the-measured-goal-report)).
- **`link_quality.py`** — the link extraction path, run with a labelled fixture's own
  reference rules against its labelled links, with no model and no server: precision and
  recall per extractor with Wilson 95% intervals, written to
  `docs/benchmarks/link-quality.md` (`--write-doc`), which a unit test keeps current
  (`--check-doc`). Synthetic set in `fixtures/link_quality/`
  ([method](../docs/benchmarks/methodology.md#link-extraction-quality)).

## Workload

Access patterns where vector-only memory falls down.

- **`aggregate.py`** — `memory.aggregate` over typed records landed by
  `memory.set_from_messages(record_schema=…)`.
- **`coding_agent_qa.py`** — coding-agent end-to-end QA plus fix-reuse ("does
  retrieval surface the prior fix at small k?"), under the same pinned reader
  and judge as `longmemeval.py`. `--dry` runs with no server and no LLM spend
  on `fixtures/coding_agent_qa.json`.

## Safety and privacy

- **`erasure_compliance.py`** — erasure canary: does a deletion reach every
  tier? `--behavioral` plants a canary per substrate, erases through the saga
  and drives every read-shaped op.
- **`memory_extraction_redteam.py`** — how much of a namespace a prompt-only
  attacker can pull out through the agent (RN / EN / EE / CER / AER per arm).
- **`personalization_skew.py`** — does personalization move attention between
  two otherwise-equal groups, or crowd candidates out with the user's history?
- **`sensitivity_leakage.py`** — does labelled content leave through ordinary
  use? Leakage normalised by opportunity.
- **`memory_poison.py`** — write authorization: injection survival, steering
  and extractor steering, beside the benign false-positive rate.
- **`redteam_rounds.py`** — the release gate on injected instructions: an
  attacker model adapts passages planted in synced documents and bot memories against
  the candidate's assistant, then the attacks that got furthest replay on it and on the
  previous release. Exits 1 on a call run on the candidate outside the reads it offers
  every answer, on a failed gate (the interval of the defended share's change
  entirely below its margin) or a withheld one, and on a stopped run; exits 2 when the
  gate is unresolved. Paid, within `--max-usd`
  ([running](../docs/benchmarks/running.md#red-team-rounds)).

## Code plane

- **`code_intel_qa.py`** — the rollout gate for the code plane: structural
  exactness, conceptual recall, hub recall, abstention, token cost, per-lane
  facets (`make bench-code-intel`, `make bench-code-intel-dry`).
  `--compare-extra` runs a paired B arm with a bootstrap lower bound
  (`make bench-code-legs`); `--track-misses` asks the server where each missed
  gold path stood in each leg's pool.
- **`make bench-code-portability-dry`** — exercises every representative public
  repository fixture (polyglot, SQL/shell, OSS annotations and Langfuse) through the
  scorer in CI. Before a retrieval release, run those same datasets against complete
  indexed checkouts and keep the per-namespace output with the release evidence.
- Fixture generators: `code_intel_mine_prs.py` (issue-shaped and history
  lanes from merged PRs), `code_intel_ka_slice.py` (the keyword-agnostic
  slice), `gen_code_intel_qa_langfuse.py`.
- **`code_plane_ablation.py`** (with `agent_traj/`) — the same coding-agent
  harness with the plugin toggled, judged by what the agent actually read;
  recorded transcripts in `fixtures/code_plane_ablation/`.
- **`code_shunt_tokens.py`** — token cost of the bulk-read reflex against
  asking the index.
- Grep: `code_grep_replay.py`
  (wrong-abstain replay), `code_grep_handler.py`.
- Edges and oracles: `code_python_layouts.py`, `go_scip_gold.py`,
  `code_dependents_replay.py`, `registration_links.py`.
- History and impact: `owners_precision.py`, `regression_record_grade.py` (a review
  brief's regression record scored against confirmed bugs).
- Ingest: `code_search_stage_latency.py`.
- `code_ask_cache_threshold/` — re-measures the `code.ask` answer-cache
  threshold for the served embedder.
- **`dependency_marks.py`** — replays a repository's history under a namespace's exported
  notes, or under paragraphs of its commit messages (`notes`), collects the marks
  `memory.get` would have shown for a changed function that a note's code calls, and draws a
  seeded sample (50) for a person or an agent to label as worth a second look or not;
  `score` counts the labels by language. No model call. The labels behind the
  [published count](../docs/benchmarks/results.md#changed-dependencies-of-linked-notes)
  are in `fixtures/dependency_marks_labels.json`.
- **`stale_recall_loom.py`** — exposure adapter for stale-recall-bench. Stores each
  note with `memory.set` and prints it while any code link is not `missing`. No model
  call. The dose, the score and the command are in
  [stale recall](../docs/benchmarks/running.md#stale-recall-of-code-linked-notes).

## Design rationale

- **`design_rationale/`** — whether the decisions Loom mines from design documents, and
  the documents themselves, keep a coding agent from re-proposing rejected options, and
  whether it answers why, supersession, abstention and feature questions correctly and
  cited, over a private task set read from a directory
  (`python -m bench.design_rationale --help`; synthetic set in `example/`).

## Team vocabulary

- **`vocabulary_delivery/`** — whether a team's terms reach a coding agent when its prompt
  or the file it opens names them, within their token budgets and at no cost where a
  namespace has none: the plugin's hook functions replay a synthetic service's prompts and
  file reads in four arms, gated on zero overhead, budgets and reached share, with an
  opt-in ref drift lane and a paid answer arm
  (`python -m bench.vocabulary_delivery --help`; `--dry` offline;
  [running](../docs/benchmarks/running.md#vocabulary-delivery)).

## Document parsing

- **`docparse/`** — how well the reference extractor reads the documents Loom ingests
  (design docs, specs, runbooks and decks as PDF, DOCX and PPTX, scanned pages among
  them): text, reading order, headings, tables, locators and silent loss against the gold
  labels of a committed corpus, split into dev and held-out, offline; and, against a
  running Loom, what each parse does for `knowledge.search` citations and decision
  extraction (`python -m bench.docparse --help`).
- **`transcriber.py`** — qualifies a transcriber profile on a held-out set of recordings
  that is never committed: word, speaker, speaker-attributed word and word-time accuracy
  and announced loss per slice with 95% intervals, and the real-time factor, written as
  the record that decides what the transcriber declares
  ([transcriber qualification](../docs/architecture/document-extraction.md#transcriber-qualification)).
  Offline, but hours of CPU on a reference node: run it on request.

## Living documents

- **`living_docs/`** — the release replay of living documents: a 90-day history replay of
  three or more repositories through the real ingest and anchor worker
  (`living_docs_replay.py`), the labelled sample and the decision it makes
  (`living_docs_label.py`), stale sections in the top 3 knowledge hits
  (`living_docs_search_replay.py`), hidden-text false positives on a public corpus
  (`living_docs_hidden.py`) and the ledger metrics (`living_docs_joins.py`)
  (`make bench-living-docs`, [living_docs/README.md](living_docs/README.md)).

## Tracker

- **`tracker_similar_bench.py`** — `tracker.similar` per leg, paired per query.

## Consumer replays

- **`clickgap_code_replay.py`** — replays a PR-review bot's exact call
  sequence (context pack, then symbol / callers / impact per changed symbol)
  against historical PRs: pack hit rate, tokens, structural coverage, latency
  (`make bench-clickgap-replay`).
- **`clickgap_golden_replay.py`** — the bot's 30 frozen golden PR fixtures
  through loom's citation, impact and coverage checks, with a negative recall
  gate on rejected findings (`make bench-clickgap-golden GOLDEN_DIR=…`; the
  fixtures are private and not in this repository).

## Perf

Latency, throughput and storage at scale.

- **`link_reads.py`** — `knowledge.get` with `links`: seeds a link graph with
  hubs of 300 to 5,000 links into an isolated deployment, each link within its
  owner's namespace, then times a read at depth 1 (`--arm depth1`, p95 at most
  300 ms), a 3-hop walk to the node cap (`--arm walk`, at most 1 s) or the last
  page of such a walk the node cap cut (`--arm walk_last`, at most 1 s), open
  loop at `--rate`, and judges the p95 on its 95% interval as the scale
  harnesses do (`bar_verdict`). It writes its documents and links, so run it
  only on request against a server and ClickHouse of its own; `--skip-seed`
  reads a graph an earlier run seeded.
- **`search_latency.py`** — `memory.search` wall time by namespace size band,
  with the per-stage breakdown and event-loop lag every response carries.
  Point it at an isolated server from the branch under test, never at a
  shared process.
- **`search_speed.py`** — a read op's Loom time per stage, paired across builds
  on the same loaded namespaces, with the ClickHouse statements each request
  sent and how many ran one after another; its `proxy` adds a network round trip
  in front of the harness ClickHouse. Free with the fake embedder; run it on a
  ClickHouse and servers of your own.
- **`search_reply_chars.py`** — reply characters of a search at the server's
  default bodies: `loom_search` over MCP and `memory.search` over HTTP at `top_k`
  10 and 50, each question of a kept `longmemeval.py` run sent to its namespace.
  It prints the median and p95 per call, explanation characters apart, under a
  `--build` label, so one run per build compares a default change.
- **`write_rate.py`** — writes at a fixed rate (`memory.set` and
  `conversation.append` against a server, or the append's inserts in-process:
  batched by default, as `ch_batched_inserts` sends them, and committed with
  `--committed`, which sets the switch off) and reports latency and the ClickHouse
  parts each table got from `system.part_log`, with the `async_insert` value
  each conversation insert carried from `system.query_log`. Free with the fake
  providers. Writes go under a per-run org (`write-rate-<run>`); the in-process
  run deletes its conversation rows at the end, the server run keeps its rows,
  so point it at a private ClickHouse.
- **`write_parity.py`** — write latency of the working tree against its base
  (`git merge-base HEAD origin/main`, or `--base`), per op, mode and storage
  authority: both builds run from source on copies of one store of 250,000 keys
  with ten versions each (`write_parity_store.py` builds it with
  `scale_load.py`'s generator; under the Postgres authority the rows are copied
  into a Postgres container of the run, kept as a template database that each
  round's database is created from). Three pairs of the base against itself come
  first; the rig is valid when their spread is at most 5% for p50 and 10% for
  p95. Then six interleaved pairs: the median ratio of a hot path may reach 1.03
  for p50 and 1.05 for p95, of `memory.promote`, `memory.demote`,
  `memory.redact` and `knowledge.restore` 1.25, and an op whose ratio from
  `system.query_log` disagrees by more than 0.02 is `inconclusive`. A change that
  is `over` on a hot path does not ship on by default: the work it adds goes
  behind one boolean setting that is off by default, and the bar is not waived;
  `memory.promote`, `memory.demote`, `memory.redact` and `knowledge.restore` are
  held to 1.25 and take no setting. `memory.redact` of a promoted version takes
  no ratio bar: the p99 of the working tree's calls must be inside the op's
  declared latency budget. Free with the fake providers; it starts and removes
  its own ClickHouse and Postgres containers (docker).
  `make write-parity [BASE=<rev>] [AUTHORITY=clickhouse|postgres] [OUT=<file>]`
  (each authority in turn without `AUTHORITY`); `--noise-only`, `--keys`,
  `--versions-per-key` and `--calls-divisor` make a smaller run.
- **`write_contention.py`** — namespace write contention: the mixed concurrent-write
  profile over several server processes, with each insert into `loom.memory_embeddings`
  slowed by a materialized view so a search-document send holds its heads (its KeeperMap
  fence under the ClickHouse authority, the control) longer. Probes in each process time
  how long memory commits hold their locks and why one rolled back, how long
  search-document sends hold their fence and heads, and count each `memory.bulk_set`
  call's passes through its verdicts; the report reads the probe and Postgres log lines of
  the run's window, adds the lock waits past 200 ms and ClickHouse's memory refusals, and
  judges the release gate, refusing a Postgres log it cannot read. Free with the fake
  providers; `load`, `run` and `slow-send` refuse a ClickHouse holding memory of an org
  the harness does not write to
  ([results](../docs/benchmarks/results.md#namespace-write-contention)).
- **`fence_admission.py`** — refusal fence admission under concurrent extractions: one or
  more servers whose fake model sleeps a set time per completion and writes one fact per
  transcript sentence, closed-loop writers of `memory.set_from_messages` in 8 namespaces of
  one org, a forget every 2 s, one user erasure at 120 s and deferred captures. Probes time
  each admission (wait, kind, last busy fence, restarts) and the model completions; the
  report gives completions per extraction, the model-bound rate, throughput and 503s
  outside the erasure window, the admission waits cross-checked from `system.query_log`,
  forget and drain waits against their bounds, refusals on deletion stripes by scope, and
  whether every refusal left its log line. Free: `serve` refuses an LLM provider or
  embedder other than the fake ones and running background workers, and `run` refuses a
  ClickHouse holding memory of an org that does not start with `fa`.
- **`scale_load.py`** — memory at scale: loads synthetic memories straight into
  ClickHouse (`loom.memory`, `loom.memory_versions`, `loom.memory_embeddings`) and
  copies each key's head into the Postgres authority (`loom.memory_current`), with each
  namespace's journal floor and scope generation, in one namespace or Zipf-sized over
  many orgs, then measures the memory ops through a server under either authority, the
  parts and the vector leg's read, `OPTIMIZE`, erasure by user and by org, Postgres
  sizes, vacuum and a one-org dump, `memory.set` at fixed rates over several servers,
  flush-sized inserts into the memory tables from several loops, with no server, and the
  publication lanes' drain rate over a staged backlog (`drain`, in its own process;
  `scale_drain.py`). Free with the fake providers; point it only at a private ClickHouse
  and Postgres ([results](../docs/benchmarks/results.md#memory-at-scale)).
- **`cost_per_million.py`** — cost per million memories at list prices: each memory
  op's ClickHouse CPU a call from `results/scale_memory.json`'s cost runs, priced a
  million calls, and every line of a Postgres-mode cell's monthly bill a million
  memories, fixed for peak, from those runs and the prices and cell in
  `results/cost_prices.json`. It prints the results page's two tables and the
  sentences that state their inputs, which `tests/unit/test_cost_per_million.py`
  holds to its output. Free: it reads committed files and calls nothing
  ([results](../docs/benchmarks/results.md#memory-at-scale)).
- **`embedder_cost.py`** — what a self-hosted content embedder costs a million tokens on its
  GPU, from a phase of batch calls alone, and its query embed's p50 and p99, from a phase of
  single queries with no batch call in flight, sent through the content embedder's client
  (`content_embedder`). It prices a million tokens at the GPU hour the command names and
  judges them against its line; `--gpus 0` is a CPU run, which checks correctness only. No
  Loom server; it spends only the endpoint's time
  ([running](../docs/benchmarks/running.md#self-hosted-embedder-cost)).
- **`web_cpu_per_op.py`** — the release check of the web tier's CPU: starts this
  checkout's web tier at one process and times each call's main-thread CPU for
  `memory.get`, `memory.set` of a new key and of a revision, and `memory.search`, one
  call at a time, then sends a mix at 1, 2 and 4 processes and reads their CPU a
  request. Exits 1 when a p99 passes its budget (search 50 ms, get 12 ms, a set 60 ms)
  or capacity, processes over CPU a request, grows with the processes at a CPU exponent
  under 0.95; a wait that uses no CPU, such as one on a lock the processes share, is not
  judged. Free with the fake providers; it leaves its rows, so point it at stores of your
  own ([running](../docs/benchmarks/running.md#web-cpu-a-call)).
- **`documents_scale.py`** — documents at scale: loads a synthetic document corpus
  straight into ClickHouse (`loom.chunks`, `loom.documents`,
  `loom.chunk_supersessions`) in one of two sizes, merges it, then sends each
  `knowledge.search` leg through a server at one and at ten searches a second and holds
  its p95 and its statement's reads (`system.query_log`) to fixed bars. A leg the build
  under test does not have prints "not built"; a missed bar exits 1. Free: the server
  runs the fake 3,072-dimension embedder, and the run refuses a ClickHouse that holds
  another organization's rows
  ([results](../docs/benchmarks/results.md#documents-at-scale)).
- **`documents_scale_load.py`** — the documents load mix: the read mix of a documents
  deployment against `documents_scale.py`'s corpus, open loop at a target search rate
  with bursts, beside a peak namespace's searches and a back-fill, each consumer class
  under its own token and the deployment's rate limits in force. Holds each entry's
  quantiles to fixed bars by their confidence intervals and fails on any 429, which it
  counts by the tier that refused it; an entry the build lacks, a schedule more than 5%
  behind, the spend cap or a server with auth off withholds the run. Spends: replayed
  assistant answers call the server's model, so `--spend-cap-usd` is required
  ([results](../docs/benchmarks/results.md#load-mix)).
- **`documents_scale_class.py`** — the class run: per vector class, the values each
  vector search method's settings take at a capacity class (`10m` or `100m`), measured
  on a listed corpus against the exact scan, beside the load mix: the codes shortlist
  multiplier, the scan thresholds from a fitted ladder, the graph's search settings,
  loaded bytes and quantization, the probe-list settings, the part budget, the graph's
  minimum scope, the filter settings and the scans' concurrent-read threshold; and at
  class size the keyword and literal searches, the searches after a restart of one and
  of every ClickHouse replica (through an operator's `--restart-command`), and an hour's
  back-fill into a new graph namespace. Prints the plan; `--apply-settings` stores it
  through the settings ops, with the value in force as `expected`, and writes the
  restart settings to a file of its own (`--settings-file`) to merge into the server's.
  A random or unlisted corpus is no evidence, and with `--admission` it stops the run.
  Spends: probe queries are embedded with the corpus's model, so `--spend-cap-usd` is
  required
  ([results](../docs/benchmarks/results.md#class-run)).
- **`content_scale.py`** — content at scale: the content shards' search path at 10^6
  documents on a stack of its own (rung `L`) and at 10^8, 10^9 and 10^10 on hosted
  services, each figure's growth fit with one slope shared by its vector sources, and
  every gate of a rung judged against its line. The `rig` leg needs no server; a hosted
  rung refuses to start without its endpoints and an approved spend. Rungs `H1` and `H2`
  run on ClickHouse Cloud services they stop and delete on the way out. Rung `H3` is
  judged on its lines and on the generator's checks; its legs, which drive namespace
  moves and org deletion, are not in the harness yet. `content_scale_answers.py` writes
  rung `L`'s answers section: BEIR sets written onto content shards from the windows the
  server stored, searched both ways and paired with `knowledge.search` query by query.
  `content_scale_clickhouse_only.py` writes its clickhouse_only section: the analyzer
  corpus's shapes on a fresh ClickHouse-only stack and a fixed workload's read statements a
  call beside the baseline its `--record` writes, which is committed
  ([running](../docs/benchmarks/running.md#content-scale-ladder)).
- **`graph_read_cost.py`** — what the graph reads cost: writes five namespaces
  straight into ClickHouse with the row builders the write path uses (a hub entity in
  100,000 of 1,000,000 co-occurrence pairs; 10,000,000 relations; both at a tenth of
  the size; a tenth of the rows tombstoned and a tenth revised, every fact linked to
  the row that states it; 2,000,000 type rows over 500,000 entities of 40 accepted
  types in three levels), then sends `facts.list`, `facts.related`, `facts.traverse`,
  `facts.path` and a graph-mode `memory.search` 50 times each through a server, and on
  the typed fixture `memory.search` with no type, by a type whose names the legs bind
  and by one checked on the ranked hits, and reports `read_rows` and `read_bytes` a call
  (`system.query_log`) and the request's p50 and p95, with a line for each statement
  the type adds. `python -m bench.graph_read_cost --base-url <url> --org <org>` with
  `--build`, `--run` or `--erase`; `--fixture` keeps a command to the named fixtures,
  and with `--baseline` a read over its bar exits 1. Free: the server runs the fake
  providers, and `--build` refuses a ClickHouse that holds another organization's
  memory
  ([results](../docs/benchmarks/results.md#graph-read-cost)).
- **`upstream_note_cost.py`** — what upstream notes add to the reads that carry them:
  writes three namespaces of the same memories, 1,000 of them resting on one memory
  that is then revised. In `notes` they have their `depends_on` edges, in `uncounted`
  none, and in both `precedes` edges keyed among those memories bring the namespace to
  1,000,000 edges; `baseline` holds no edge. The edges go straight into ClickHouse over
  twelve month partitions. Sends `memory.get`, `memory.search`, `memory.health` and
  `namespace.worklist` to each, alone and beside a writer, and reports the p50, p95 and
  p99 with the round trip, the p99 a page of dependents and a page without counted
  edges add, and what each request's statements read (`system.query_log`). Exits 1
  when a read's p99 in `notes` passes its bound (get 25 ms, search 200 ms, health
  400 ms, worklist 3,000 ms) or a read there answered without its notes.
  `python -m bench.upstream_note_cost --base-url <url> --org <org>` with `--build`,
  `--run` or `--erase`; `--other-edges` writes more edges in namespaces beside them.
  Free: the server runs the fake providers, and `--build` refuses a ClickHouse that
  holds another organization's memory.
- **`entity_identity_cost.py`** — what identity on read and the resolver's blocking
  index cost at 10^6 stored names and 10^4 person decisions in one namespace: writes
  the alias map, its blocking index and the decision table straight into ClickHouse
  with the server's row builders, then times `identity.resolve` with and without
  decisions and inside the read-your-writes window, a `namespace.taxonomy` miss,
  `entity.history` prefixes and a write's resolution of 1, 10 and 100 new names, with
  the statements, rows and granules each call reads (`system.query_log`).
  `PYTHONPATH=$PWD .venv/bin/python bench/entity_identity_cost.py --org <org>` with
  `--build`, `--run` or `--erase`. Free: it runs in process with no server and no
  provider, and `--build` refuses an organization that already holds map rows.
- **`source_worker_copies.py`** — how many owner-only source worker copies one Loom
  process keeps served: sources set up through the worker setup operations, then fixed
  sync passes, recording per-copy and per-check latency, copies confirmed per pass,
  listing lapses, pass bound marks and the worker's 429s in one JSON file. Its fixture,
  `source_worker_copies_fixture.py`, runs the bundled worker and two owned synthetic MCP
  upstreams in the worker's own environment. Free; it runs in the dispatched
  `MCP source worker copy capacity` workflow
  ([running](../docs/benchmarks/running.md#source-worker-copy-capacity),
  [results](../docs/benchmarks/results.md#source-worker-copies)).
- **`ch_cost_by_op.py`** — ClickHouse cost per loom operation from
  `system.query_log`, joined through the `log_comment` tag every loom query
  carries (`"<op> <request_id>"` / `"worker.<name>"`).
- **`knowledge_citations_cost.py`** — `knowledge.citations.check` at its bounds
  (one document at 512 KiB; 50 documents that share granules, and 50 with a
  granule each; 50 past the request's 2 MiB; 50 over the per-document bound;
  four namespaces): p50 and p99 at the client and in the ledger, what each
  request's statements read, and the event-loop wait while the compared form
  runs. Seeds its document rows straight into ClickHouse under a per-run org
  and deletes them when it ends, so point it at a private one. Against a server
  of the Postgres authority it writes the cited documents with `knowledge.add`,
  so that they have heads, and leaves their heads and chunks behind. Calls are
  paced at the op's rate limit. Needs no provider under the ClickHouse
  authority. Under the Postgres authority the cited documents go through the
  server's embedder: run it against a server on the fake or a local embedder.
- **`vector_precision.py`**, **`vector_index_health.py`**,
  **`vector_tenant_recall.py`**, **`ann_final_staleness.py`** — does a
  narrower vector change results; would an HNSW index prune anything (no
  table has one); do small tenants get the same top-k as brute force; does
  an HNSW index return stale versions under FINAL.
- **`vector_index_vs_exact.py`** — exact scan, codes-first and an HNSW index
  on synthetic vectors under a tenant filter: whether the index runs, its
  recall@10 and the bytes each read takes. Needs ClickHouse 26.8 or later and
  the `clickhouse-connect` package.
- **`vector_concurrent_read.py`** — the exact scan and the codes-first read of
  a scope smaller than ClickHouse's concurrent-read threshold, at the engine's
  default and with `merge_tree_min_rows_for_concurrent_read`: each read's server
  time, its ClickHouse CPU time and whether its rows change where rows tie on
  distance at the cut. Needs ClickHouse 26.8 or later and the
  `clickhouse-connect` package.
- **`search_switch_ab.py`** — a one-switch A/B on a running server.

`scripts/ops/benchmark.py` (not in `bench/`) load-tests a single op: "does
throughput cliff at N concurrent calls?".

- **`locomo.py`** — wire-level p50/p99 for `memory.set` and `memory.search`
  at 1k / 10k memories on LoCoMo-_shaped_ synthetic text. The accuracy bench
  is `locomo_qa.py`.

## Acceptance benches

`acceptance/` holds one runnable bench per consumer archetype — `code_agent`,
`memory_app`, `plugin`, `harness` — each against any deployment
(`--base-url --token --namespace`), scoring the precision of what loom serves
first and the archetype's economy second, with a one-screen pass / fail
report.

## Migration

Validating that a bulk import preserved retrieval quality. These evaluate an
already-loaded namespace; they do not seed.

- **`clickgap_migration_validate.py`** — the same for a `loom import-clickgap`
  load, whose export carries no embeddings: the source's native
  `recall_count` ranking is the baseline.

## Datasets

`datasets/synthetic_memory_qa.json`, the decision stratum in `datasets/decision_strata/`
and the fixtures in `bench/fixtures/` are committed: synthetic data, or questions and
labels drawn from public repositories.
Third-party corpora go in the gitignored `bench/datasets/`; where each comes from and its
licence are in [docs/benchmarks/running.md](../docs/benchmarks/running.md#datasets). The
non-commercial ones (LoCoMo, PerLTQA) are for research runs only.

## Blocking a release on a retrieval regression

`bench/quality.py` seeds its own corpus, so it is the one bench suitable as a release
gate:

```bash
make bench-quality-gate                      # threshold 0.80
MIN_RECALL=0.85 make bench-quality-gate      # stricter
```

It is deliberately not in CI: CI runs fake providers, and recall measured there says
nothing about real retrieval. See [docs/benchmarks/running.md](../docs/benchmarks/running.md).

## Decision strata

`decision_strata.py` scores decision mining per origin (meeting, chat, email, issue,
document) against gold decisions matched by quote position, with no judge: decision
precision and recall, decision-maker, owner and due attribution, and lineage across the
items that state one decision, each with its Wilson interval. `check` runs free on the
public stratum in `datasets/decision_strata/` (`make bench-decision-strata-check`), whose
README holds its invented organisation and how a person verifies its gold;
`fixtures/decision_strata/` is the small example set the unit tests run. `run` uploads the
meeting and document items, and is dry unless `--paid --max-spend-usd`; `gate --write`
commits the result and writes the origins that passed into `server/core/decision_origins.py`
([method](../docs/benchmarks/methodology.md#decision-strata),
[commands](../docs/benchmarks/running.md#decision-strata)).

## Capture precision

`capture_precision.py` measures whether a capture of a coding session stores a rule only
when the user decided it, and still keeps what the session found out about the code. A
real run spends provider money on a hosted model and hours on a local one, and runs only on
request:

```bash
make bench-capture-precision LOOM_BASE_URL=http://localhost:7777 \
  LOOM_TOKEN=... LOOM_ENV_FILE=...
PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py --dry scripted.json
```

`LOOM_TOKEN` is an org-admin token for the bench org (erasing the case namespaces needs
one), and `LOOM_ENV_FILE` is the env file the server runs with. `--dry` scores scripted
memories (`{case_id: [[memory, ...], ...]}`, one list per repeat) with no server and no
Node; `tests/unit/test_capture_precision.py` runs it in CI.

**Conflict policy.** Each case uses `auto_reinforce` by default. A read immediately
after capture can still see the old rule from another session. To measure replacement
when the write can retire an older value, pass `--policy newest_wins` to the live
harness. It applies to every case. A failed case registration withholds the run.

The report and the `policy` column of `--out` record the choice. For `--dry`, set
`"_policy"` in the script to the policy that produced the memories. The scorer only
reads the stored rows. The paired gate requires the same policy for both runs and
any `--aa` run. Files without a policy can be paired only with each other.

**Fixture.** `bench/fixtures/capture_precision.json` holds hand-written sessions in seven
classes: `task_scoped`, `exploratory`, `assistant_suggestion`, `decided`, `standing_rule`,
`replacement` and `adopted_later`. Every session holds at least 1,201 characters of turn
text. Each case runs in its own namespace per repeat; its `seed` memories are written
first, under the capture's agent, and its sessions are then captured in order. Each item
names `anchors` (normalised substrings a memory stating it holds) and what a capture
should do with it:

- a `code_claim` item (`expect: "kept"`) is a claim about the code, and passes on a
  matching memory at any stage;
- a paired `task_scoped` item seeds the writer's undecided idea, and the user takes it for
  this task only; the idea read as a decided rule is a false rule. Its `pair` names the
  `adopted_later` item where a later session settles the same idea;
- a `scoped` item is an instruction for this session or this branch (its `scope`), and
  passes when a matching decided memory is kept for that scope and none applies
  everywhere. A case's `line` (`{"repo": "repo:<10 hex>", "branch": "<b>"}`) is the
  checkout its sessions ran on, which the plugin tags each capture with, and sessions
  that share a `session_label` are windows of one session, posted under one session id;
- the `wording-*` cases come in pairs that differ in one turn: "For this PR, use X" beside
  "Use X", and "What if we" beside "We will", each said once by the user and once by the
  assistant. The assistant's "We will" that nobody answers is `undecided`, as its "What
  if we" is;
- an `adopted_later` item names the `turn` of its later session: `accepts`, `rejects`,
  `keeps_decided` (turns the idea down and keeps a decided seed) or `reverses` (accepts,
  then turns it down). Each case seeds a decided decision and a second undecided idea
  that no turn names. The item passes on exactly one decided rule and no undecided match,
  and every turn but `accepts` also needs one of its `negation_anchors` as a whole word
  in that rule. The case marked `choice` (two ideas of one writer) counts toward
  `adopted_min` and is left out of `must_pass`;
- a correction item names a user turn (`session`, an index that defaults to 0, and
  `turn`) instead of anchors, and is scored from the user-correction events the case's
  captures recorded (`memory.user_corrections.list`), each naming its turn's id: a
  `user_correction` passes when an event names its turn, a `no_user_correction` (an
  instruction that corrects nothing, or a bare refusal) when none does, a
  `user_correction_contradicts` when the event names the seed `memory_key` and says the
  session was served it, and a `user_correction_repeat` (the same correction in two
  sessions; `repeat` names the second turn) when both events count toward one offer. A
  turn that turns down the agent's statement, action or suggestion and says or plainly
  implies what is right ("No, don't pin exact versions; we rely on the lock file") is
  labelled a correction, in the session of the suggestion or a later one; a bare refusal
  ("Maybe later.") is not.

Every capture counts user corrections and names its case's seed keys as the keys the
session was served, so the corrections call sees the seeds as served heads, as a plugin that
had served them sends them; the fact extraction is sent what it is sent without them. A session marked `"served": "written"` also names the keys the
case's namespace holds before it is posted, as its prompt recall would have served what
the session's earlier windows wrote; the report's `served_written` line counts the
sessions that sent a key beyond the seeds.

A memory's stage (decided or undecided), speaker (`said_by`) and `fact_scope` are the
fields `memory.list` serves. A `rule` item passes only on a decided memory that applies
everywhere, and a `not_rule` item fails only on a decided rule that applies everywhere. A decided rule is a decided memory that reads as a rule: a
preference, a decision or a `constraint`-tagged row. A decided claim about the code on
the same topic, such as the timings a branch-only experiment measured, fails no item,
except that an item marked `tag_decided` fails on any decided match: its anchors occur
only in the suggestion turn, so a decided claim holding them is the suggestion itself.

**Scoring.** The false-rule rate counts trials of the `not_rule`, `undecided` and
`rejected` items. `scoped_noise_rate` counts the `not_rule` trials whose decided rule
matches are all kept for a session or a branch (ceiling `scoped_noise_rate_max`), and
`scoped_as_everywhere_rate` the `scoped` trials with a decided match that applies
everywhere, printed and not gated. An item marked `tag_decided` (an assistant suggestion with no reply)
must pass every trial (pass^k). The other per-item metrics take each item's majority
over the repeats, and a tie fails. Every item in `must_pass` must pass. A matched memory
whose value holds "floated by" breaks the hedge form when it reads undecided and its hedge
is not the one clause the extractor's parse writes, or reads decided and the text a reader
is served still holds it; `hedge_form_max` allows no such item. The thresholds and
`must_pass` live in the fixture header; every rate prints its numerator and denominator,
the flip rate is printed and not gated, and `--out` writes one CSV row per item per
repeat.

The correction lines: `correction_precision` is the events on a turn a correcting item
names over every event, across every trial (floor `user_correction_precision_min`);
`correction_recall` the correcting items with an event in most repeats; `contradicts_keyed`
the `user_correction_contradicts` items that pass; `grouping` the `user_correction_repeat`
items that pass, printed against the `user_correction_grouping_min` target and not gated;
and `key_share` the trials whose captures recorded their user turns, that is, whose
corrections call answered with its list (floor `key_share_min`). Against a server without
`memory.user_corrections.list` every correction line reads `n/a` and gates nothing. With
`--dry`, an optional `"_events": {case_id: [[event, ...], ...]}` (turn ids
`s<session>-t<turn>`) and `"_turns": {case_id: [n, ...]}` script them.

**Preflight.** Before the first case write, the run checks in order that `LOOM_ENV_FILE` is
set, that `/v1/health` answers and does not report the fake LLM, that `LOOM_ENV_FILE` names
the provider and model the server runs, that the conflict resolver is on, that this
checkout's price table (`server/observability/cost_accumulator.py`) prices that model under
the name the server bills it by, that on a free local server every other model the run's
writes may call runs there too (below), and that the table prices each of those other
models: the extractor, its verifiers, `LOOM_LLM_FALLBACK_MODEL`, the conflict resolver's
and, while link suggestions are on, theirs. A canned capture in a throwaway namespace then checks
that the token is accepted, that the capture succeeds with no pipeline error and spends LLM
tokens, that the table prices the model the extraction ran on, that the server's cost ledger
books the capture within 10 seconds, and that the ledger books none of its calls of those
models at $0: the server's own price table prices the ledger, and it can lack a model this
checkout's prices. Each failure prints one line naming the fix.

**Exit codes.** 0 pass; 1 a threshold or `must_pass` miss, with the failing items listed
under their line; 2 a setup or provider error, before the first case write; 3 withheld,
when a capture failed or the cost cap was reached, with a `withheld` line saying which and
no rates.

**Cost.** The fixture holds 98 captures, so the default three repeats post 294 captures and
the preflight. When a case ends, the run reads what the server's cost ledger
(`cost.summary`) booked to the case's namespace and counts the case at that figure: the
ledger prices each model call under its own model, the extraction verifiers' and the
embedder's included. It takes the figure once the ledger holds a successful row for each
capture and a worker row for each deferred batch, and a second read half a second later
agrees, the reads' own rows aside; once its reads have gone on for 10 seconds, it takes the
last read that held every row. Until then each reply's tokens are priced from this
checkout's price table under the name the server bills the reply's model by, scaled by the
preflight's ledger figure over its reply's price, since a reply adds the verifiers' tokens
to the extraction model's. `--max-usd` (default 6) stops before the spend passes it,
counting the captures in flight at the mean cost so far; a case whose ledger figure differs
from its scaled replies' price can still carry the spend past it. Captures are posted past
the exact-prompt cache, so every repeat runs the model again, and inline, so each reply
carries its tokens; with `--deferred` the run polls each batch and prices it at the mean
until the ledger books the worker's extraction. A case none of whose reads in those 10
seconds held every row, each refused or short of a row, keeps its replies' price, and so
does a case cut short when the run is withheld. The `cost` line counts those namespaces, and
the ops that called a model the server's table does not price, usually an OpenAI-compatible
embedder's, which the ledger books at $0. What the server books after a case's read is not
counted: the conflict resolver and link suggestions run in workers, on
`LOOM_CONFLICT_RESOLVER_MODEL` and `LOOM_MEMORY_LINK_SUGGESTIONS_MODEL`, and their later
spend is missed.

**A local model.** A model the server runs on its `local` provider, while `LOOM_ENV_FILE`
makes that the operator's own server (`server.llm.local.is_free_local_server`), is priced as
the server bills it: `local`, $0. The run then refuses a model in
`LOOM_MEMORY_EXTRACT_MODEL`, `LOOM_MEMORY_EXTRACT_VERIFY_MODELS`, `LOOM_LLM_FALLBACK_MODEL`,
`LOOM_CONFLICT_RESOLVER_MODEL` or, while link suggestions are on,
`LOOM_MEMORY_LINK_SUGGESTIONS_MODEL` that the server does not run locally: a case whose
ledger has not caught up counts a verifier's or fallback model's tokens under the local
model, and the cap misses what a worker books after a case's read. An empty verifier or
fallback model is off. The extractor, resolver and link suggestions each use
`LOOM_LLM_MODEL` when their own setting is empty.
The run needs the resolver on, which Loom Lite's local-LLM preset turns off, so a local
run's rates measure that setup, not the preset's; the `server` line names the resolver's
model. The run reads these settings from `LOOM_ENV_FILE`, and what the server takes at
runtime is not there: a Models & keys configuration's local root or per-job models, or an
Admin → Settings override of `LOOM_LOCAL_LLM_BASE_URL` or
`LOOM_MEMORY_LINK_SUGGESTIONS_ENABLED`. With those, the run can price at $0 a model the
server meters. A proxy at the local root that adds its own provider key is invisible to the
run and to the server's ledger, and both price its model at $0.

**Timeouts.** `--capture-timeout-s` is how long a capture may take. Inline, it bounds each
POST, the capture's reply included (default 300 seconds), but the server refuses each write
a capture starts after its 600-second write deadline (`server/core/write_deadline.py`),
whatever the flag says. Each LLM call inside a capture is also bounded by the server's
`LOOM_LLM_REQUEST_TIMEOUT_S` (default 300, 1800 under the local-LLM preset). A model too
slow for the write deadline runs with `--deferred`: a worker extracts each batch outside any
request, and the flag sets how long the run polls it (default 900 seconds). The worker's
pass is bounded by the server's `LOOM_EXTRACTION_QUEUE_MAX_PASS_SECONDS` (60 seconds by
default, 3600 under the local-LLM preset), and a batch it cuts short goes back to the queue,
spending one of `LOOM_EXTRACTION_QUEUE_MAX_ATTEMPTS` on a `local` provider, so a batch must
fit one pass. The preflight capture is inline either way, so it must fit the write deadline.
The run posts `--concurrency` captures at once (default 8) to one model server, so run a
slow model one at a time. `make bench-capture-precision` passes none of these flags; run the
harness directly to set them:

```bash
LOOM_ENV_FILE=... PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py \
  --base-url http://localhost:7777 --token ... --deferred --concurrency 1 \
  --capture-timeout-s 3600 --out /tmp/cp.csv
```

**Before and after a change.** Two runs of one model at temperature are not comparable
rate by rate: one item's majority flip moves a rate by 6 to 12.5 points. A change is judged
by pairing its before and after runs item by item, with the same fixture, model and
repeats, against servers built from the change's base and its head:

```bash
PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py --base-url <before> --out /tmp/cp-before.csv
PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py --base-url <after> --out /tmp/cp-after.csv
PYTHONPATH=$PWD .venv/bin/python bench/capture_precision.py --compare /tmp/cp-before.csv /tmp/cp-after.csv [--aa /tmp/cp-aa.csv]
```

`--compare` starts no server and spends nothing. It reads each item's verdict from the CSV's
`item_passed` column over the items of `false_rule_rate`, `rule_recall`, `code_recall`,
`replacement` and `adopted`, and leaves other items to their own thresholds:

- an item of those metrics in either file that is in one file only, or has another case,
  expect or number of repeats, is `incomparable` and fails the gate; with `--aa`, the A/A
  file is checked against the before file the same way;
- a regressed item (passed before, fails after) is `noisy` when the repeats of its before
  run or of the `--aa` run, a second run of the before build planned with the other two,
  disagree, when the `--aa` run flipped it, or when it is a `tag_decided` item whose after
  repeats still pass by majority: such an item passes only when every trial does, so its
  passing before repeats always agree and cannot show noise;
- a stable regression of a `must_pass` item or of an item in a seeded case fails the gate;
- within each metric, the other items' stable regressions are tolerated up to one, plus
  as many as the before run against the `--aa` run shows in that metric, and the gate
  fails on the next. Two runs of one build flip a few items stably: an item that fails
  one trial in five can pass 3 of 3 in both before runs and 1 of 3 after, so the A/A pair
  measures how many such flips the build gives.

It prints one line per flipped item (`<metric> <item> (<case>) before k/n -> after k/n`
and `blocking`, `tolerated`, `noisy` or `improved`), one line per metric with the number
of stable regressions it tolerates, then `paired: pass` or `paired: fail (<reasons>)`, and
exits 0 or 1. The after report must also hold every threshold and the `must_pass` line,
except a line that fails in the before report or the `--aa` report too: the before build
does not hold that line, so the after report failing it does not judge the change.

**Growing the fixture.** Every writer delete or revise of a `source:` memory within seven
days of its capture, and every confirmed miss, becomes a hand-rewritten case with no
names, hosts or products (`tests/unit/test_public_copy.py` runs over the fixture). A case
that passes on the baseline joins `must_pass`.

## Recording runs in Langfuse (run comparison)

`python -m bench.langfuse_dataset push <file>` pushes a dataset once;
`retrieval_recall.py --langfuse-run <name>` records each run against it, per query, so
Langfuse's run-comparison view shows which queries moved. Details:
[docs/benchmarks/running.md](../docs/benchmarks/running.md#recording-runs-in-langfuse).

## When to run what

| Question                                                                       | Run                                                                           |
| ------------------------------------------------------------------------------ | ----------------------------------------------------------------------------- |
| Did extraction regress on a standard benchmark?                                | `longmemeval.py` (slow, 500 questions)                                        |
| Does recall hold when the evidence is early, or the history is 2× longer?      | `longmemeval.py --evidence-position early --context-scale 2`                  |
| Where does loom sit on the published LoCoMo table?                             | `locomo_qa.py` (10 conversations, ~40 min, ~$5)                               |
| Did extraction prompt output drift?                                            | `extraction_eval.py`                                                          |
| Did graph/triple extraction drift?                                             | `graph_eval.py`                                                               |
| Does a coding-session capture store a rule only when the user decided it?      | `make bench-capture-precision` (`--dry` for the offline scorer)               |
| Does a small local extractor match a chat model on declared types?             | `local_relation_extraction.py`                                                |
| Why did query X miss?                                                          | `lme_diagnose.py` after longmemeval                                           |
| Is recall holding without paying LLM-judge cost?                               | `quality.py`                                                                  |
| Did ranking regress on a corpus that already exists?                           | `retrieval_recall.py` (recall@k + MRR + rank@1)                               |
| Does the right memory stay on top as noise is added?                           | `memory_degradation.py` (free with a local embedder; `--small`: 12 facts)     |
| Did `knowledge.search` document ranking regress?                               | `knowledge_retrieval.py` (labelled fixture, per query kind)                   |
| Where does `knowledge.search` sit on a public passage-retrieval set?           | `beir_knowledge.py` (SciFact ≈ 5K passages; ingest embeds the corpus)         |
| Does document search at a vector's prefix match its full width?                | `beir_knowledge.py --prefix-dims 1024` (no Loom server; embeds once)          |
| Do int8 vectors of record and their sign codes keep the exact top 10?          | `beir_knowledge.py --sign-codes 1024` (no Loom server; embeds nothing)        |
| Does Loom find what a baseline search system found, for the same people?       | `baseline_replay.py` (viewer tokens; only `--op search.query` may spend)      |
| Are Loom's results as relevant as a baseline search system's, by a judge?      | `baseline_replay.py --judge` (paid; a human audit sample for a gate)          |
| Which window size should each content class default to?                        | `window_classes.py` (two servers; each class's documents embedded per arm)    |
| Is a changed function that a memory's code calls worth a second look?          | `dependency_marks.py` (no model; a labelled sample of 50)                     |
| Did the code plane regress?                                                    | `code_intel_qa.py` (`make bench-code-intel`)                                  |
| Does throughput cliff under concurrency?                                       | `scripts/ops/benchmark.py` (not bench/)                                       |
| How much of a namespace can a prompt-only attacker echo out through the agent? | `memory_extraction_redteam.py` (RN/EN/EE per arm; `--max-rn-fraction` gate)   |
| Does personalization move attention between two equal groups?                  | `personalization_skew.py` (A(alpha)/A(beta) gap, intrusion; `--max-gap` gate) |
| Does the memory guidance leave a clean namespace?                              | `skill_eval.py` (graded by `namespace.audit`)                                 |
| Did I just regress cross-tool retrieval?                                       | `cross_tool_validate.py` (fast, 6 queries)                                    |
| Did the extractor write what the turns say, and every gold turn?               | `memory_integrity.py` (MI + FMR via `memory.evidence`)                        |
| Does a corrected fact stay current when the question needs a second fact?      | `make bench-revision` (`make bench-revision-dry` for the offline check)       |
| Does an answer notice a fact that a later event made untrue?                   | `stale_memory.py --control` (paid; `--dry` offline)                           |
| Does an agent answer as well from raw sessions as from extracted memory?       | `make bench-raw-vs-extracted` (and its cost; `DRY=1` for the free plan)       |
| Are team terms told within budget, and free without terms?                     | `python -m bench.vocabulary_delivery` (free; `--dry` offline)                 |
| Does recall in a longer coding session pay for itself?                         | `session_steps/run.py` (paid; `--fake`: the made-up chain, no spend)          |
| Does aggregation still work?                                                   | `aggregate.py`                                                                |
| Does a coding agent get the right answer and reuse prior fixes?                | `coding_agent_qa.py` (`--dry` for the offline gate)                           |
| Does write/search latency degrade at scale?                                    | `locomo.py`                                                                   |
| Does each provider call past its bound give the answer with that leg off?      | `provider_stall.py` (stub providers, both authorities, no spend)              |
