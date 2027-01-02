# Software factory evaluation

The evaluator asks a coding agent to fix a public issue in its ordinary checkout.
Harbor runs Claude Code through the factory's solver, collects its native trajectory
and passes the resulting implementation to a separate hidden verifier. The evaluator
provides no custom coding loop, source tools or completion review. The Loom arms run
Loom's Claude Code plugin at its defaults, as a user does, except that session memory
is off ([what the hooks
do](../features/integrations/claude-code.md#what-the-hooks-do)). Otherwise Claude
chooses its reads, edits, commands, retrieval and stopping point, unless a per-attempt
budget cap ends the session first.

## Shared execution and project profiles

`examples/software_factory/harbor/` owns environment setup, frozen schedules,
measurement and reports. `evals/<id>/` supplies public issues, repository revisions,
source roots, dependency locks, historical facts, index recipes and grading. The
implemented profile is a Python E2E evaluation of Flask. Language and source-root
lists allow a future profile to describe a repository with several languages.

The public command builds pinned dependencies and isolated services, prepares the
indexes and historical memory, qualifies the grading contract and starts Harbor. It
records exact owned resources for cleanup. Provider credentials and raw sessions
stay outside public result bundles.

`run --attempt-budget-usd <usd>` ends each coding session once Claude Code's
reported spend passes that amount, so a session can spend more than the amount;
`plan --attempt-budget-usd <usd>` shows the value among the solver options. Without
the flag, coding sessions have no dollar cap.

- A stopped attempt is graded and kept as an agent error with `budget_stopped` set;
  the per-arm summaries and the report count these stops. The attempt's session
  token totals stay unknown, because Claude Code's result has zero top-level usage.
  Claude Code can stop before it runs a tool its last response asked for, so after a
  stop, a tool call counts only when the main stream or the trajectory records its
  result. The attempt's whole cost still counts in the paired cost targets, so the
  cap, like the model, defines its own cohort; `summary.json`, the comparison
  report, the chart page and `results.json` state it.
- The cap never covers the blind judge, Loom's own model calls or setup.
- The corrections study refuses the flag. `plan` and `run` refuse it with
  `--disable-prompt-caching`, and `run` with `FACTORY_ANTHROPIC_WORKSPACE_MANIFEST`
  set: those prompt-cache checks accept an attempt only when Claude Code reported its
  session token totals, which a stopped session lacks. `--budget-usd`, a gateway
  allowance, is refused.

`run --max-spend-usd <usd>` is required. In the primary study, before each live
attempt and each blind judgment, the controller stops the run when the spend so far
plus one more at the $3.60 planning figure could pass that amount. The spend so far is
metered setup and Loom spend, reservations in flight, and each finished attempt's and
judgment's reported cost; an unreported solver or judgment cost counts at the planning
figure. The check bounds only what it sees:

- The last attempt or judgment it admits can pass the amount by what it costs over
  $3.60. `--attempt-budget-usd` limits only the solver session's share of that.
- An unreported solver or judgment cost can be more than the $3.60 it counts at; an
  attempt's Loom requests are metered beside it.
- Setup spend before the first attempt is metered but not checked.

The launcher refuses an amount below $3.60, which admits no attempt. A stopped run
exits with status 3 and does not resume: `resume` refuses its unfinished live phase.
The corrections study stops before each attempt with its own repeat rule.

A primary run writes its totals to `spending-summary.json` in the output directory
before any paid request, at the start of the live job and after each attempt and
judgment. The launching user can read that file, while the study folder beside it
stays the controller's alone, so an operator can watch the spend during the run.

## Treatments

Five arms receive the same original issue, model, pinned agent version, base
checkout image, resources and hidden grading contract:

- No Loom connection.
- Loom with a tree-sitter code index.
- Loom with a tree-sitter code index and historical memory.
- Loom with a SCIP code index.
- Loom with a SCIP code index and historical memory.

Loom arms load Loom's Claude Code plugin, which brings its MCP server, hooks and
skills. Every arm runs one solver, the factory's subclass of Harbor's Claude Code
agent: it adds the attempt's task env to its own and, when that env holds the plugin's
`--settings` text, loads the plugin with `--plugin-dir` and passes it with `--settings`.
Harbor starts the task's container with that env but scrubs secret values from a
trial's files by the agent's and the verifiers' env, not the task's, so the merge is
what keeps the attempt's token out of them. The baseline's task holds no settings, so
it runs Harbor's own command. Every image carries Node for the hooks; the Loom image
adds two layers, the plugin checkout and the project instructions, because one copy of
both would rewrite the owner of `/opt` and `/workspace`.

The baseline image adds one layer to the same common image: a `CLAUDE.md` of
public-domain prose (PEP 8, vendored with its upstream commit and digest, with no
sentence that names a person, a tool or a product) cut to the size of what the Loom arms
add, so the arms differ in what the context says and not in how much of it there is.

Before the live job the primary study measures that size for each task, and the measured
sessions send nothing to the provider. It runs the solver's own command in the task's
images against a stand-in for the provider on the container's loopback, which saves the
session's first main request and never answers it, so the session stops before its end
hook. The container holds a placeholder provider key: the measurement refuses an env
that holds the provider key, the gateway token or another provider credential Harbor
reads, and refuses unless it saved exactly one main request, from a session that for a
Loom arm shows what the audit requires of its attempts: the plugin loaded with both Loom
skills, a memory arm's primer delivered and the Loom server connected with its tools. A
Loom session there uses a token of its own with the grants of the arm's attempts; a
memory arm's env names a memory namespace of its own, which setup seeds and certifies
like an attempt's, so no attempt's namespace changes. The index audit runs again after
the measurement, and the measurement namespace goes with the run's ClickHouse volume. A
model request the Loom server makes meanwhile, for that seeding or its own background
work, is metered with the rest of setup's spend.

The size is in characters of the request's system prompt and messages, tools excluded.
The neutral text ends at the sentence nearest to the Loom arms' mean less the common
image's request, and once more without the text Claude Code wraps around a `CLAUDE.md`
when the first cut misses. The baseline's request must come within 2% of that mean, or
preparation stops.

The report sets each baseline attempt's provider-counted first-prompt input tokens
beside each Loom arm's mean for the task, failed treatments left out, and marks one more
than 15% off as unmatched; it is shown, not dropped. That count includes the tool
definitions, which the neutral text is not sized to, and a Loom arm's include the Loom
server's tools, so the report also gives each task's measured tool-definition
characters.

The plugin finds its code scope from the checkout's `origin` remote, and setup checks,
with a separate credential of the same grants, that it finds the attempt's. A memory
arm's env names its memory namespace (`LOOM_NAMESPACE`). Every Loom arm's env turns
session memory off (`LOOM_SESSION_MEMORY=off`): no later session reads an attempt's
namespace, so what the plugin would learn from the session changes no result, and the
server bills that extraction under no attempt's token. The
[corrections study](#corrections-study) measures session memory. A code-only arm runs
the plugin's code plane, which lists the code tools alone and captures nothing; it has
no historical memory namespace or memory write permission. The model decides whether to
call any advertised tool. No result-count or response budget override is supplied by the
evaluation.

Every attempt has separate credentials. Each memory attempt starts with its own
writable history, preventing earlier attempts from supplying solutions to later
ones. The historical facts have public sources and cutoffs before each issue's
base. Some facts link to native code symbols. Setup replays an older source head,
advances to the buggy base, checks changed anchors and revises one independently
sourced fact. This verifies a replayed memory lifecycle, rather than measuring
months of autonomous learning. Historical knowledge is extra information, so the
contrast does not isolate linking from access to that knowledge.

Historical revision transitions apply Loom's native file deletion to text paths
present in the earlier verified Git source and absent from the next. Source
receipts retain those exact paths and retirement counts. Full index audits check
the resulting live rows against the current source before coding begins.

## Grading and accounting

Base and reference controls use Harbor's built-in oracle without model calls.
Unchanged source must fail the hidden checks; the published fix must pass. These
controls qualify the same frozen grading contract before coding begins.

The coding environment has the public base checkout and its tests. Hidden tests
and reference fixes remain outside it. Harbor collects implementation files as a
native artifact and restores them into the separate verifier. The verifier checks
source paths and sizes, reconstructs its own workspace and runs the fixed hidden
tests. Agent-authored tests do not replace the hidden tests. Full-suite regressions
are measured against the unchanged base. A posthoc blind judge sees the original
issue, public historical facts and candidate source differences; it cannot send
feedback to the coding agent. `run --blind-judge off` freezes the judge off in the
plan: the live job ends after its attempts, `study judge` refuses, the spend check
and summary count no judgment, the reports say that hidden tests alone grade, and
`summary.json` and `results.json` record the judge as off. The launch record freezes
`--arms` and `--blind-judge`, and resume keeps them.

Harbor's trajectory supplies total tool calls, Loom calls and generation cost,
including recorded subagent activity. Session input, output and cache token totals
come from the result event Claude Code prints when the session ends, and agent time
is the agent execution interval in Harbor's trial result. Tokens already include
cache usage in native prompt totals; reporting does not add cache tokens twice.
Explicit test commands are observable in shell calls; tests hidden inside scripts
are not classified as test runs.

Each attempt also reports what the plugin's hooks added to its session, from the
session transcripts Harbor keeps under `agent/sessions`. Claude Code records a hook's
JSON `additionalContext` on any event, and plain output at SessionStart and
UserPromptSubmit, where it adds that output to the context; plain output of a tool
hook never reaches the model and is not counted. Per hook event the attempt reports
the injections and their characters, and for each injection the memory keys its item
lines cite and the repository files it names. The transcripts hold no token count per
injection, and none is estimated. An attempt with no Loom tool call and no hook-added
text is no Loom use; a Loom arm whose every attempt is no Loom use is reported as
uninformative about Loom, whatever its reward.

A Loom attempt whose session shows no loaded plugin, including one whose session never
started, is a failed treatment, not a result. The paired analysis lists it apart and
computes no contrast while one stands; the reports, summaries and charts count it but
leave it out of every result total, rate and mean, its trial goes to a derived Harbor
view of its own that no comparison names, a public bundle marks it and is not complete,
and its spend shows in its own attempt rows and the run's spending summary. One failed
treatment also fails the fairness audit's plugin row, and the primary study replays no
attempt, so no later attempt can make the run qualify: before the next attempt, before a
cache wait, or, after the last attempt, before the audits, the live run stops once a
Loom attempt was a failed treatment. It exits with status 3 and the reason, as a spend
stop does, and does not resume.

Authenticated attempt subjects attribute Loom provider events and persisted
memory versions. Initialization and refusal events retain their native scope
semantics and cost. Initialization events do not stand in for selected tool
calls. Missing usage remains unknown. Source index fingerprints before and after
each attempt detect mutation. Setup and judging costs remain separate from agent
cost; infrastructure and invoice reconciliation are outside that measure.

In both studies, an upstream error status settles its reservation at $0 and leaves
the controller's gateway open: the response carries no usage, so nothing is left to
reconcile. A transport error, a timeout or a cancellation may have been billed, so it
still blocks every later request. The runtime's memory loop starts the event emitter
before its first pass, so worker cost events reach the ledger.

## Corrections study

The corrections study asks whether Loom's capture spares a developer from repeating
the same correction. A profile with a `conventions.json` (Flask) runs eight tasks in
base-commit order as one series per arm and repeat: No Loom, session memory (the
plugin's default), recording only, and both. After each task the harness checks the
agent's diff against the active conventions and resumes the session with a correction
turn, at most twice. The correction turn is a scripted user message sent with
`claude --resume`; nothing forces a tool call. A ledger row counts the conventions
corrected, the ones already corrected on an earlier task of the series, and what Loom put
in front of the agent. The study is an internal decision tool: its numbers inform Loom's
defaults and do not go to the [results ledger](../benchmarks/results.md).

- **Attempts.** Every `claude -p` process writes its own stream file; cost and tokens
  are summed over them. Loom arms load the plugin with `--plugin-dir` on every process,
  because Harbor gives each run its own `CLAUDE_CONFIG_DIR`, and the task declares no
  MCP entry since the plugin brings its own. The plugin's SessionEnd hook hands its
  sends to a detached copy; the run waits for it before the verifier.
- **Namespaces, tokens, billing.** Each Loom series has its own namespace, kept across
  its tasks, in one org per launch. Every attempt of a series uses one token subject,
  minted just before the attempt, so a later task can read the evidence turns an
  earlier one wrote while recording is off. An attempt is billed by its subject inside
  its time window, which ends when its trial returns so the harness's own reads stay
  out, plus the extraction queue's rows for its session ids (those carry no subject),
  read right after the attempt and before the runtime is removed. Loom arms
  get no code scope: a token names one org, and each task's code index lives in its
  own.
- **Runtime.** The server keeps `background_workers` off; its memory loop also runs the
  extraction queue that replays the plugin's deferred session memory. Every server
  model role whose default names another model is pinned to the runtime's model, and
  `prepare` refuses the launch unless `bench.models_used --check-model` agrees. A
  capture preflight proves, before any attempt, that a deferred batch is replayed,
  billed and readable by a second token of the same subject. After each Loom attempt a
  capture barrier waits for the queue to empty and proves the capture per process: a
  done batch per process for session memory, the task prompt and each correction prompt
  for recording.
- **Spend.** The gateway has no allowance. `--max-spend-usd` is checked by the
  controller before each attempt: metered Loom spend, reservations in flight and the
  solver's receipts, plus one more attempt at the planning figure, or a whole repeat
  before a repeat's first attempt.
- **Failures.** A verifier-only failure is kept with `resolved` null in every arm. Any
  other failed Loom attempt is replayed only when nothing of it reached the series
  namespace; one recorded tool call's observation row is enough to withhold the series
  as `tainted_replay`, because a replay would read its own earlier work. A Loom arm at a
  per-attempt failure rate p keeps (1 − p)^8 of its series.
- **Stops.** A launch never resumes. A stop exports whole finished repeats, ends the
  launch and prints the relaunch command; a relaunch runs the repeats after them with
  the same qualified conventions.
- **Verdicts.** `corrections report` reads each Loom arm against No Loom with
  `bench.session_ab`'s count-metric verdict: a normalized-gain bound, a pooled sign-flip
  test, every repository's mean, and the same verdict with each withheld series at zero.
  One repository is descriptive only. The stale-rule count is taken only after the new
  rule was stated, and read against No Loom's over the same tasks. Loom-initiated turns
  are hook turns plus the attention items the agent relayed as a question.

## Comparison and reproducibility

The primary study runs the profile's three primary issues, three repeats and
five arms: 45 attempts. `run --arms` names fewer: the baseline and at least one
Loom arm, kept in the fixed order. The seed orders the issues alone, so the issue
order does not change with the arms; the analysis keeps only the contrasts whose
two arms ran. The corrections study's series also runs the five tasks the profile
adds for it. Each round runs the run's arms for each issue in a fixed order,
serially and without Harbor retries, so arm position is not randomized.
Every failure remains included, except a failed treatment, which is counted apart
(above). Repeats do not create independent issues, and three issues do not establish
a general result across repositories.

Native results stay immutable. Derived Harbor views align matching issue/repeat
rows across arms and record the original identifiers and source hashes. Reports
contain per-arm, per-scenario and per-attempt measurements, with matched partial
comparisons and explicit pending values. Public export derives allowlisted
measurements from the original artifacts and publishes source fingerprints.
No cost, time or quality benefit is established before qualified measurements.

See the [example](../../examples/software_factory/README.md),
[reproduction instructions](../../examples/software_factory/evals/flask/REPRODUCE.md)
and [report layout](../../examples/software_factory/harbor/README.md).

The Python profile indexes the original implementation, tests and documentation
for every Loom arm. Its compiler tree uses the same public text roots. Hidden paths
and binary fixtures stay local; native repository exclusions match the public text
exporter's hidden-path rule. The verifier accepts implementation changes only; index
coverage does not widen the candidate artifact boundary. Historical source hashes
cover the indexed text at each revision. Expanded coverage is recorded separately
from cohorts whose index held only implementation files.
