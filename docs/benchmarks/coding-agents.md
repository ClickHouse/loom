# Coding agents fixing bugs, with and without Loom

This page reports one run in which a coding agent fixes real bugs in public repositories,
with and without Loom, graded by hidden tests. In this run no Loom arm meets its cost and
time targets: sessions with the code index are not distinguishable from plain sessions,
sessions that also get memory cost more, every arm fixes the same bugs, and no session
calls a Loom tool. The page gives the method, the result with its noise, the findings that
explain it, how the current plugin differs from the measured one, the limits and every
session's figures.

The harness and its session files are not in this repository. The
[results ledger](./results.md) lists only numbers that a committed file reproduces, so this
run is reported here and not there, and the [coverage matrix](./coverage.md) keeps
code-agent outcome at **Partial**.

## What is measured

| Measure           | Definition                                                                                                                                              |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Agent cost        | The session's model bill: the tokens of every model request at the provider's prices, prompt caching included. Recomputed from token counts.            |
| Wall time         | Seconds from the session's start to its end, the commands the agent runs included.                                                                      |
| Model requests    | Requests the client sends to the model in the session.                                                                                                  |
| Bugs fixed        | Sessions whose change passes the task's hidden tests. The agent never sees those tests or the reference fix.                                            |
| Loom server spend | Model calls Loom's server makes for the session, from its cost ledger. Building the index and the memory happens before the session and is not counted. |

Cost and time are compared against sessions of the same agent with no Loom connection.
The targets were set before the run: 10% lower cost and time for the index arms, 20% lower
for the arms that add memory, with no fewer bugs fixed.

## Method

### Tasks

Seven tasks from four public Python repositories: Django (one), xarray (two), pylint
(three) and SymPy (one).

- Each task is a merged change that fixes a bug and closes one issue. The agent gets the
  issue's title and body as opened, in a checkout at the commit before the fix (the base
  commit).
- The report holds no diff and states no fix.
- The report names neither a file nor a definition that the reference fix changes. A
  report that names the file leaves a code index nothing to locate.
- The reference fix changes two to four source files and passes the hidden tests on all
  seven tasks.

### Arms

| Arm                          | What the session has                                                                                                            |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| No Loom                      | The agent's own tools, no plugin, no Loom connection.                                                                           |
| Index                        | The [Claude Code plugin](../features/integrations/claude-code.md) and a fast-tier (tree-sitter) code index, prompt pointers on. |
| Index + memory               | The same, and memory built from earlier fixes in the repository.                                                                |
| Compiler-tier index          | As Index, on an index that also holds the compiler tier ([two tiers](../features/code-index/overview.md#two-tiers)).            |
| Compiler-tier index + memory | As Index + memory, on that index.                                                                                               |

- **Index.** The repository is indexed before the session at the task's base commit. With
  pointers on, the plugin searches the index with the prompt and adds paths and line
  ranges to it ([what a prompt gets](../features/integrations/claude-code.md#what-a-prompt-gets)).
  The option that has a model pick the pointers for a bug report is off, so Loom's server
  makes no model call.
- **Memory.** Before the session, memory is built from agent sessions on eight earlier
  fixes of the same repository (changes to source and tests), each before the task's base
  commit. The eight are chosen from the report's text and the repository's history alone:
  recent fixes, first those that change a file the report names. The choice never reads
  the reference fix, so the memory is not selected to be about the code the task changes.
- **Same inputs.** The ten sessions of a task share one base commit, one checkout tree
  and one prompt.

### Session conditions

| Condition | Value                                                                                                                                                                |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Model     | `claude-sonnet-5-5` for every request of every arm                                                                                                                   |
| Client    | Claude Code 2.1.332, Loom plugin 1.2.133                                                                                                                             |
| Sessions  | 7 tasks × 5 arms × 2 repetitions = 70, all complete and graded                                                                                                       |
| Caching   | Every session starts cold: its first request reads no cached token in 70 of 70 sessions. Prompt caching is on inside a session.                                      |
| Schedule  | A task's five arms are queued together and start within about two minutes of each other, five sessions at a time. The arms' order rotates from one task to the next. |
| Host      | One Linux host; its one-minute load at session start averages 17.3 to 18.0 in every arm.                                                                             |

### Noise

The same arm run twice gives the noise. No Loom repetition 2 against repetition 1, sums
over the seven tasks: cost −6.3% [−25, +17], wall time +29.6% [−11, +104].

From the spread between a task's two sessions of one arm, over all five arms, two arms
that do not differ land within **−10.5% to +11.8% on cost** and **−23.2% to +30.2% on wall
time** (typical-task figure, 14 pairs, 95%). A comparison is read as outside noise only
when its typical-task figure is beyond that band and its interval excludes zero.

### Leak guard

A session must not be able to read the task's fix. The guard checks, per task and per
session:

- The clones of the repository that Loom indexes hold neither the fix nor any commit
  after the base commit.
- No source of the memory is the task's fix, and each is cut at an ancestor of the base
  commit. One xarray task ran with seven of eight sources: the eighth was dropped because
  its session fetched from the code host.
- No Loom session was handed a line that only the reference fix has, a line of the hidden
  tests, or an identifier of the fix.
- No session of the 70 called a web tool, tried the code host or a mirror, read a commit
  after the base commit, or read a path outside its sandbox.

One anomaly: the four memory sessions of one pylint task were handed a memory that names
a path absent from the base tree. The path is not a file of the fix.

### Independent recomputation

A second pass recomputed the figures from the session files with separate code: cost
from token counts (within $0.000001 of the client's own figure in each session, $8.5061
in all), request counts against the model proxy's log (equal in 70 of 70), the paired
comparisons and the intervals. Both passes agree on every point estimate and differ by
less than two points on interval bounds, so intervals are given in whole points.

## Result

Sums over the 14 sessions of each arm:

| Arm                          | Agent cost | Wall time | Model requests | Bugs fixed | Loom server spend |
| ---------------------------- | ---------: | --------: | -------------: | ---------- | ----------------- |
| No Loom                      |    $1.5853 |     832 s |            125 | 6 of 14    | none              |
| Index                        |    $1.5340 |     669 s |            114 | 6 of 14    | $0                |
| Index + memory               |    $1.9619 |   1,181 s |            146 | 6 of 14    | $0                |
| Compiler-tier index          |    $1.5744 |     736 s |            114 | 6 of 14    | $0                |
| Compiler-tier index + memory |    $1.8504 |   1,472 s |            131 | 6 of 14    | $0                |

Against No Loom. A pair is one task in one repetition (14 pairs). "Sums" is the ratio of
the arm's total to No Loom's; "typical task" is the geometric mean of the 14 ratios.
Intervals are 95%, from a [bootstrap](./methodology.md#paired-clustered-bootstrap) that
resamples tasks and then repetitions. Negative is lower than No Loom.

| Arm                          | Cost, sums       | Cost, typical task | Wall time, sums    | Wall time, typical task | Requests, sums   | Reading                                    |
| ---------------------------- | ---------------- | -----------------: | ------------------ | ----------------------: | ---------------- | ------------------------------------------ |
| Index                        | −3.2% [−19, +16] |              −3.1% | −19.6% [−45, +18]  |                  −12.1% | −8.8% [−28, +14] | inside noise                               |
| Index + memory               | +23.8% [+6, +42] |             +22.5% | +41.9% [−17, +91]  |                  +35.3% | +16.8% [−9, +53] | cost outside noise                         |
| Compiler-tier index          | −0.7% [−11, +11] |              +0.2% | −11.5% [−33, +20]  |                   −7.2% | −8.8% [−24, +13] | inside noise; the tier is not tested       |
| Compiler-tier index + memory | +16.7% [−5, +45] |             +14.2% | +76.9% [+14, +194] |                  +58.0% | +4.8% [−21, +37] | time outside noise; the tier is not tested |

- **Memory added to an index arm** (28 pairs, both tiers): cost +22.6% [+7, +41], wall
  time +88.7% [+32, +168]. Cost is higher in 22 of 28 pairs and time in 21.
- **Bugs fixed:** each task has one outcome across its ten sessions. Three tasks pass in
  all ten and four fail in all ten.
- **Spend:** the agent's model bill is $8.5061 for the 70 sessions, about $0.12 a
  session. Loom's server made no model call in the 56 Loom sessions.
- **Without caching:** repriced with every input token at the uncached price, the same
  readings hold: Index −6.8%, Index + memory +37.1%.

## What the result means

- **No arm met its targets.** The index arms' cost is 3.2% and 0.7% below No Loom's
  against a 10% target. Their time figures, 19.6% and 11.5% lower, pass 10% on paper and
  are inside noise. The memory arms moved the wrong way.
- **The index arm is not distinguishable from plain sessions on tasks this short.** Its
  cost and time figures are inside the band that two runs of the same arm produce. That
  is "not shown", not "no effect".
- **Memory as delivered in the measured build cost more.** Adding it to an index arm
  raises cost by about a fifth, outside noise.
- **The same bugs are fixed with and without Loom.**
- **No session called a Loom tool.** The run measures what the plugin's hooks hand to the
  model. It does not measure Loom's MCP tools.

## Findings that explain it

**No Loom tool call in 56 Loom sessions.**

- The client lists the Loom tools by name and loads a tool's schema on a tool search. No
  session ran a tool search, so no Loom tool's schema was loaded.
- With pointers on, the measured plugin's instruction block tells the model to call
  `loom_code_search` "only when none came or none fits the task".
- The model worked through shell commands: 98 to 133 shell calls in each Loom arm, and
  the client's edit tool in 5 of 56 Loom sessions.
- What reached the model is hook text: about 440 bytes a session in the Index arm and
  about 4,260 in Index + memory. The first request grows by about 800 tokens in the index
  arms and 2,600 in the memory arms.

**The pointers were not on the fix.**

- A file of the reference fix was pointed in 3 of 7 tasks, a definition it edits in 0 of 7.
- Two reports written on a repository's issue form were pointed at the form's template
  file.
- Both tiers were handed the same pointers on all seven tasks.

**A plain session leaves little to save.**

- A No Loom session is a median 8.5 requests and $0.111.
- The cold first request is 44% of No Loom's cost. Locating the code is 13% of cost and
  10% of time, which is the most a perfect pointer can remove.
- The No Loom agent's first command names a file of the fix in 10 of 14 sessions. Requests
  before the first edit are 3.9 in No Loom and 3.6 to 4.7 in the Loom arms.

**The memory was mostly about other code.**

- The built memory is linked to a definition the fix edits in 1 of 7 tasks.
- The session primer was about other code in 7 of 7 tasks, and the prompt recall in 6 of 7.
  Recall confidence was 0.70 for the one memory on the fix and 0.63 to 0.69 for the six
  that were not, against a gate of 0.5.
- In the one task with memory on the fix, the memory sessions took no fewer requests than
  the others.
- A memory session used more requests than the index session of the same task and
  repetition in 15 of 28 pairs, fewer in 7. The three largest excesses are extra reads and
  test runs. No session opened or edited a file because a memory named it, and nothing in
  the transcripts ties the extra work to a memory's text.

**Wall time rests on a few long test commands.** 28 of 630 steps take over 30 seconds
and hold 35% of all seconds; each runs a test command. Without those steps the Index
arm's time equals No Loom's.

**The compiler tier reached one session of 28.** The pointers do not differ between
tiers, and the one hook that reads compiler-resolved callers
([blast radius](../features/integrations/claude-code.md#what-the-hooks-do)) runs after
the client's edit tools, which the model rarely used.

**The plugin's fixed cost.** Hooks wait 2.1 seconds a session in the Index arm and 4.5 in
Index + memory: 4.4% and 5.4% of the arm's wall time.

## How the current plugin differs from the measured one

The run measured plugin 1.2.133. The current plugin and server differ from it in these
behaviours, none of which this run measures:

| Area              | Measured build                                                       | Current behaviour                                                                                                                                                                        |
| ----------------- | -------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Tool loading      | Every Loom tool needs a tool search before its first call.           | In an indexed checkout a plugin session loads `loom_code_edit_context` with its first request ([tool loading](../features/integrations/claude-code.md#claude-does-not-call-loom-tools)). |
| Instruction block | Names `loom_code_search` only.                                       | Also names `loom_code_edit_context` for reading two or more named definitions in one call.                                                                                               |
| Named definitions | A name that several files define returns up to ten bodies.           | A batched `code.edit_context` returns one body when the batch's other names place it, and lists the rest as candidates.                                                                  |
| Session primer    | Searches memory for the project before any prompt exists.            | Where prompt recall is on, a new session's primer runs no search and lists pinned and newest memories.                                                                                   |
| Prompt recall     | Sends a memory at confidence 0.5 or more, whatever code it is about. | Leaves a memory of code in the checkout to the read of its file, unless the prompt names that code.                                                                                      |
| Fix memories      | A fix memory cut to one line reads as a defect the file still has.   | The cut line opens by saying a fix is recorded and, where its code links show it, where the fix was.                                                                                     |
| Pointer search    | Searches a pasted issue form with its headings.                      | Leaves the form's heading lines and empty fields out of the query.                                                                                                                       |

The instruction block's line that limits `loom_code_search` to prompts whose pointers do
not fit is the same in both.

## Limits

- **Seven tasks, two repetitions.** "Inside noise" means not shown. From this run's
  spread, detecting a 10% cost difference needs about 30 tasks at three repetitions, and
  both targets about 40 tasks at three repetitions. More repetitions of seven tasks do not
  help, because the spread between tasks does not shrink with them.
- **One model, one client, one language.** Four Python repositories, three of the seven
  tasks from one of them.
- **Short sessions.** A median of 7 to 8.5 requests an arm. A fixed first request and a
  file the agent finds with its first command leave a code index little to remove.
- **The compiler tier is not exercised.** The two compiler-tier arms repeat the fast-tier
  treatment.
- **Loom's MCP tools are not exercised.** No session called one.
- **Memory about the changed code is not tested.** The memory comes from recent earlier
  fixes and is on a definition of the fix in one task.
- **Wall time** is measured with five sessions at a time on one host and depends on which
  test command the model runs.
- **Use of memory is read from calls and visible text.** The model's thinking is not in
  the transcripts.
- **Not in the bill:** index construction, memory construction and Loom's operating cost.

## What is measured next

Three measurements are in progress. None has a result yet, and this page states no number
for them.

- **Longer sessions:** a task set whose plain sessions take 15 or more requests.
- **Memory about the code being changed:** an arm whose memory is about the code the
  task changes.
- **The current build:** the same arms on the plugin and server with the behaviours in
  [the table above](#how-the-current-plugin-differs-from-the-measured-one).

A result enters the [results ledger](./results.md#adding-a-result) when its harness and
per-session artifact are committed with a reproduction command.

## Every session

Agent cost / wall time / model requests, repetition 1 then repetition 2. The letters tell
a repository's tasks apart.

| Task     | Arm                          | Repetition 1          | Repetition 2          | Hidden tests |
| -------- | ---------------------------- | --------------------- | --------------------- | ------------ |
| Django   | No Loom                      | $0.126 / 36.1 s / 10  | $0.128 / 39.9 s / 11  | pass, pass   |
| Django   | Index                        | $0.088 / 24.1 s / 6   | $0.112 / 34.4 s / 7   | pass, pass   |
| Django   | Index + memory               | $0.194 / 76.2 s / 16  | $0.154 / 51.3 s / 11  | pass, pass   |
| Django   | Compiler-tier index          | $0.100 / 29.8 s / 7   | $0.105 / 36.2 s / 6   | pass, pass   |
| Django   | Compiler-tier index + memory | $0.113 / 32.9 s / 7   | $0.165 / 65.5 s / 13  | pass, pass   |
| xarray A | No Loom                      | $0.106 / 26.2 s / 6   | $0.096 / 31.4 s / 5   | fail, fail   |
| xarray A | Index                        | $0.121 / 43.7 s / 8   | $0.119 / 42.4 s / 7   | fail, fail   |
| xarray A | Index + memory               | $0.162 / 67.2 s / 8   | $0.144 / 68.3 s / 9   | fail, fail   |
| xarray A | Compiler-tier index          | $0.128 / 47.5 s / 9   | $0.122 / 37.4 s / 7   | fail, fail   |
| xarray A | Compiler-tier index + memory | $0.127 / 43.3 s / 8   | $0.101 / 30.1 s / 4   | fail, fail   |
| xarray B | No Loom                      | $0.202 / 155.0 s / 18 | $0.126 / 148.1 s / 9  | fail, fail   |
| xarray B | Index                        | $0.130 / 151.4 s / 11 | $0.119 / 35.4 s / 9   | fail, fail   |
| xarray B | Index + memory               | $0.215 / 293.0 s / 16 | $0.217 / 255.8 s / 22 | fail, fail   |
| xarray B | Compiler-tier index          | $0.190 / 208.0 s / 16 | $0.127 / 75.2 s / 10  | fail, fail   |
| xarray B | Compiler-tier index + memory | $0.139 / 185.9 s / 9  | $0.225 / 252.3 s / 17 | fail, fail   |
| pylint A | No Loom                      | $0.072 / 17.6 s / 5   | $0.066 / 14.1 s / 4   | pass, pass   |
| pylint A | Index                        | $0.068 / 16.3 s / 4   | $0.083 / 20.3 s / 6   | pass, pass   |
| pylint A | Index + memory               | $0.087 / 31.1 s / 6   | $0.089 / 31.3 s / 7   | pass, pass   |
| pylint A | Compiler-tier index          | $0.086 / 30.1 s / 7   | $0.071 / 14.6 s / 4   | pass, pass   |
| pylint A | Compiler-tier index + memory | $0.081 / 21.5 s / 5   | $0.077 / 19.7 s / 4   | pass, pass   |
| pylint B | No Loom                      | $0.099 / 34.0 s / 7   | $0.116 / 56.9 s / 9   | pass, pass   |
| pylint B | Index                        | $0.090 / 32.7 s / 6   | $0.092 / 31.5 s / 7   | pass, pass   |
| pylint B | Index + memory               | $0.097 / 25.2 s / 6   | $0.093 / 32.8 s / 6   | pass, pass   |
| pylint B | Compiler-tier index          | $0.091 / 25.5 s / 6   | $0.089 / 33.0 s / 6   | pass, pass   |
| pylint B | Compiler-tier index + memory | $0.090 / 31.0 s / 6   | $0.100 / 40.1 s / 7   | pass, pass   |
| pylint C | No Loom                      | $0.097 / 35.6 s / 8   | $0.071 / 19.8 s / 3   | fail, fail   |
| pylint C | Index                        | $0.082 / 28.4 s / 5   | $0.073 / 19.6 s / 3   | fail, fail   |
| pylint C | Index + memory               | $0.094 / 22.4 s / 6   | $0.094 / 26.8 s / 5   | fail, fail   |
| pylint C | Compiler-tier index          | $0.086 / 20.5 s / 5   | $0.090 / 29.8 s / 5   | fail, fail   |
| pylint C | Compiler-tier index + memory | $0.100 / 109.2 s / 6  | $0.103 / 103.0 s / 6  | fail, fail   |
| SymPy    | No Loom                      | $0.116 / 57.9 s / 12  | $0.163 / 159.6 s / 18 | fail, fail   |
| SymPy    | Index                        | $0.173 / 102.1 s / 17 | $0.186 / 86.8 s / 18  | fail, fail   |
| SymPy    | Index + memory               | $0.175 / 130.2 s / 15 | $0.147 / 69.0 s / 13  | fail, fail   |
| SymPy    | Compiler-tier index          | $0.125 / 40.4 s / 10  | $0.165 / 108.3 s / 16 | fail, fail   |
| SymPy    | Compiler-tier index + memory | $0.254 / 349.8 s / 23 | $0.176 / 187.6 s / 16 | fail, fail   |

Costs are rounded to a tenth of a cent, so sums of this table differ from the result
table's by under a cent.

## Related

- [Results](./results.md#with-and-without-loom): the committed paired runs on read-only
  developer questions.
- [Evaluate Loom](../getting-started/evaluate.md#compare-coding-agents-with-and-without-memory):
  run a paired comparison on your own repository and tasks.
- [Offer Loom in an agent platform or factory](../guides/agent-platforms.md#diagnose-agents-that-never-call-the-tools):
  what to check when an agent never calls the tools.
- [Methodology](./methodology.md): how a delta is judged against noise.
