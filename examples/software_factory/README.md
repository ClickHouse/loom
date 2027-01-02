# Software factory evaluations

Use the [Claude Code setup recipe](SETUP.md) to configure your own factory with
the same Loom plugin and source instructions used in the benchmark.

Run the Python E2E example with a local Docker daemon:

```bash
python3 -m examples.software_factory plan
python3 -m examples.software_factory plan --pilot-task pallets__flask-4230
ANTHROPIC_API_KEY=... python3 -m examples.software_factory run --pilot-task pallets__flask-4230 --max-spend-usd 30 --output ./factory-pilot
```

Harbor runs Claude Code in a normal checkout. Claude follows shared project
instructions and chooses its tool calls, edits, test commands and stopping point,
unless a per-attempt budget cap ends the session first. The evaluator supplies the
original issue, a shared submission note, and the environment, then grades the
submitted implementation in a separate container. It adds no coding loop, custom
source tools or completion review. The Loom arms run Loom's Claude Code plugin as a
user installs it, hooks and skills included, except that session memory is off.

The comparison has five arms:

- Claude Code without Loom.
- Claude Code with Loom's tree-sitter code index.
- Claude Code with Loom's tree-sitter code index and historical memory.
- Claude Code with Loom's SCIP code index.
- Claude Code with Loom's SCIP code index and historical memory.

Every repetition completes all five arms in this order for each scenario
before the next repetition starts. `run --arms` compares fewer: the baseline
and at least one Loom arm, kept in this order. `run --blind-judge off` skips the
blind judgments, so the hidden tests alone grade each attempt. The launch record
freezes both, and resume keeps them. A three-arm pilot with no judge:

```bash
ANTHROPIC_API_KEY=... python3 -m examples.software_factory run --eval flask --pilot-task pallets__flask-4230 --arms baseline,loom-scip,loom-scip-memory --blind-judge off --attempt-budget-usd 1.00 --max-spend-usd 20 --output ./factory-cohort
```

All arms use the same model, pinned Claude Code version, issue, base checkout,
resources and hidden verifier. Loom-enabled arms load the plugin, which brings
its own MCP server, with scoped credentials. Code-only arms run it on the code
plane alone and have no memory namespace. Each memory attempt has its own
writable namespace seeded with the same 30 historical facts, 14 linked to code.
Facts come from public sources before the issue's base revision; the issue
prompt holds none, and the plugin may add recalled ones beside it. The memory
contrast measures both access to historical knowledge and native memory
capability, rather than linking alone.

All arms start from the same agent image, which carries Node for the plugin's
hooks. The four Loom arms add two image layers: the plugin checkout and
[project instructions](harbor/project-guidance.md) in
`/workspace/CLAUDE.md`. The guide describes indexed definitions, callers,
tests and linked history. Claude chooses its tools. The baseline adds one layer
instead: a `/workspace/CLAUDE.md` of public-domain PEP 8 prose
([source](harbor/neutral-guidance/source.json)) cut, per task, to the size of
what the Loom arms' instructions and hooks add to a session's first request.
Preparation measures that size against a stand-in for the provider: the measured
session holds no provider credential and sends nothing to the provider. The
protocol freezes the instruction texts and hashes. Published runs retain the
guidance from their serving revision.

Every arm runs one solver: the factory's subclass of Harbor's Claude Code agent, which
loads the plugin with `--plugin-dir` when the attempt's task env holds the plugin's
`--settings` text. A Loom attempt's env names the server, the attempt's token, its org
and, for a memory arm, its memory namespace; the baseline's task holds none. The plugin
runs at its defaults, as a user runs it, except that session memory is off ([what the
hooks do](../../docs/features/integrations/claude-code.md#what-the-hooks-do)). Reports
record startup connection state, advertised Loom tools, the plugin, its Loom skills and
its startup context separately from selected calls.

Setup checks, with a separate credential that has the same grants, that the plugin
finds the attempt's code scope and that its MCP endpoint returns source from the
frozen index. The fairness audit checks the scheduled configuration, the plugin's
settings and tree, and the native startup receipt.
Harbor scores every completed attempt, including sessions that receive no Loom
source. The comparison reports source delivery and selected tool calls alongside
the outcome; source delivery counts Loom tool results, not source the plugin's hooks
add. Local search remains available to every arm, except that in the Loom arms the
plugin's code hook answers a whole-file read of a large indexed file, or a one-file
symbol search, from the index.

Three public issues, five arms and three repeats produce 45 coding sessions.
Six base/reference controls qualify the grader without model calls. Nine blind
judgments assess submitted fixes after coding. Each attempt starts a fresh
Claude Code session. The report averages the session cost and agent time and
retains Anthropic’s cache token counts.

`--pilot-task` runs one selected issue once in each of the run's arms, with two
base/reference controls and, unless the judge is off, one blind judgment. It preserves
the issue, historical facts, hidden tests and full regression checks. Setup builds
compiler artifacts, native indexes and memory namespaces for the selected task. A
single-issue pilot gives descriptive results. Keep every pilot, including negative and
failed attempts, and declare the task before running. Resume uses the selection frozen
in the launch record.

Run the callback-order pilot with provider prompt caching disabled:

```bash
python3 -m examples.software_factory run --pilot-task pallets__flask-4230 --disable-prompt-caching --max-spend-usd 30 --output ./factory-uncached
```

For fresh provider cache starts, set `FACTORY_ANTHROPIC_WORKSPACE_MANIFEST` to the
path of a private JSON file. Supply `{"key_files": ["first.key", "second.key", "..."]}`
for workspace-scoped keys, or `{"key_file": "service.key", "workspace_ids": ["wrkspc_...", "..."]}`
for an unscoped key. Relative key paths start in the manifest's directory. List
one unused workspace per scheduled attempt. Use `ANTHROPIC_API_KEY` from a separate
workspace for setup and judging. The launcher checks the provider's workspace
headers before running. The report checks first-request cache reads for every
attempt, and Claude Code keeps caching within each session.

Use `--disable-prompt-caching` for an uncached comparison with the same
`ANTHROPIC_API_KEY` for every attempt. The pilot skips expiry waits and checks
Anthropic's cache reads and writes for each complete Claude Code session.

Omit `--pilot-task` to run the full matrix:

```bash
ANTHROPIC_API_KEY=... python3 -m examples.software_factory run --max-spend-usd 200 --output ./factory-run
```

Harbor's native trajectory supplies total tool calls, Loom tool calls and reported
generation cost, including recorded subagent activity. Claude Code's session
transcripts supply what the Loom plugin's hooks added, per hook event, with the
memory keys and files each addition named. A Loom attempt whose session shows no
loaded plugin is a failed treatment, not a result, and stops the run.
Session input, output and cache token totals come from the result event Claude Code
prints when the session ends; first-request counts come from the first response.
Agent time comes from Harbor's trial result. Loom's server ledger supplies
attributed provider usage and persisted memory writes. Missing measurements stay
unknown. Provider cost combines solver and Loom usage; setup and posthoc judging
stay separate. Infrastructure and invoice reconciliation are outside that cost
measure. The blind judge uses the pinned Claude Code image with structured output
and separate native usage receipts. It receives the public issue, pre-task project
documents, base source and anonymized candidate changes in a read-only environment.
Its rubric asks the judge to justify decisions from that evidence. The independent
verifier provides the executable issue grade.

The launcher automates dependencies, isolated services, indexes, historical memory and
native Harbor jobs. Coding, control solutions, indexing, builds and grading have no
execution deadline. `run --attempt-budget-usd` caps each coding session, and the
required `run --max-spend-usd` stops the run before an attempt or blind judgment when
one more at the $3.60 planning figure could pass it; [the
architecture](../../docs/architecture/software-factory-evaluation.md) says what each
cap counts, what it stops and what stays uncapped. The commands here set
`--max-spend-usd` to the plan's attempts and blind judgments at that figure, rounded
up to the next $10; with `--blind-judge off` the plan holds no judgments. Harbor does
not retry failed trials. Explicit resume preserves frozen inputs and refuses
interrupted paid requests that need reconciliation:

```bash
ANTHROPIC_API_KEY=... python3 -m examples.software_factory resume --output ./factory-run
python3 -m examples.software_factory cleanup --output ./factory-run
```

Cleanup removes the run's recorded dependency, compiler and Harbor images along
with its Loom services. Build receipts and results stay in the output directory.
Reports and charts are generated before coding, after each finished attempt and
at completion. See [Harbor reports](harbor/README.md).

[Flask](evals/flask/README.md) is the implemented Python profile; its
[reproduction instructions](evals/flask/REPRODUCE.md) describe the public issues,
source pins and historical memory. `--eval flask` selects it explicitly.
The [evaluation findings](evals/flask/LEARNINGS.md) link observations to fixes,
validation limits and retained negative results.

Shared execution, accounting and reports live in `harbor/`. Project-specific source,
dependencies, index recipes, historical facts and grading live in `evals/<id>/`.
A suite declares `languages` and `source_roots`, allowing a future profile to cover
several languages in one checkout. `factory/` supplies data types and evaluator
utilities; it does not execute the benchmark's coding agent.
