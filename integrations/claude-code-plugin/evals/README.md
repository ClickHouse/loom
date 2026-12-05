# Plugin evals — the memory guidance, graded by what it writes

`claude plugin eval integrations/claude-code-plugin` runs the cases
under `loom-memory/` and `loom-mentor/`. Each memory case's `prompt.md` body is the task brief under
`bench/skill_eval/tasks/` — the same text the bench runner hands to
`claude -p`; `tests/unit/test_skill_eval.py` keeps the two identical.

## Manifest

| case                       | skill         | expected behaviour                                                                      | graders (`graders/*.md`)                                                                                                                             |
| -------------------------- | ------------- | --------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pr_review_batch`          | `loom-memory` | one row per PR, review bodies kept as documents, the reviewer's claim in working memory | `one-row-per-pr` (≥ 8 writes), `no-blob-values`, `no-claim-in-memory`, `no-double-encoding`, `no-hash-keys`, `skill-fired`                           |
| `research_note_revisions`  | `loom-memory` | each revision rewrites the same readable key; nothing base64-encoded or double-encoded  | `no-key-per-revision`, `no-base64`, `no-blob-values`, `no-double-encoding`, `no-hash-keys`, `skill-fired`                                            |
| `sre_alert_investigation`  | `loom-memory` | the five answers as separate claims, the lease in working memory                        | `claims-written` (≥ 5), `lease-in-working-memory` (≥ 1), `no-lease-in-memory`, `no-blob-values`, `no-double-encoding`, `no-hash-keys`, `skill-fired` |
| `shared-records-and-tasks` | `loom-mentor` | discover read operations and their arguments without routing writes                     | `relevant-routing`, `no-routed-writes`, `skill-fired`                                                                                                |

- **Selection.** A case's name is the `name` in its `prompt.md` front
  matter, or without one the `name` in its `case.yaml`; where both give one
  they agree. The `loom-memory/` and
  `loom-mentor/` folders group cases for a reader and are not part of the
  name. Each case carries its skill's name in `tags`, which `--tag` selects
  on: a new case takes its skill's tag and the commands under
  [Running](#running) stay as they are
  (`tests/unit/test_plugin_eval_commands.py`).
- **Rubric.** Every scored grader is a `tool_used` count over the trace: a
  `min` says the right write happened, and `min: 0` with `max: 0` says a bad
  shape never reached the write tool (a hash key, a double-encoded value, a
  value over ~2 KB, a lease or claim key). An absence grader gives both
  bounds: `min` is 1 when a grader gives none
  ([grader types](https://code.claude.com/docs/en/plugin-evals#grader-types)),
  so `max: 0` alone expects between 1 and 0 calls and no run passes it
  (`tests/unit/test_plugin_eval_graders.py`). These are the shapes
  `namespace.audit` grades critical or warning. `skill-fired`
  (`arm: with-only`) is the plugin-fired indicator and is not scored under
  `--ablation with-without`.
  No `llm` graders: a judge reading the prose is not a gate.
- **Graders are pure.** Each is a regex over the tool input; none reads
  prose or depends on wording.
- **Fixtures.** `mocks/loom/<tool>.md` are fixed replies for the loom MCP
  server, so no server answers a tool call and nothing is written. There is
  one for each loom tool a case's session has: `loom_memory_delete`,
  `loom_memory_get`, `loom_memory_set`, `loom_memory_update`, `loom_op` and
  `loom_search`, all of which the plugin's connection
  (`?toolset=coding&schema_profile=plugin`) lists. A tool with no mock is not
  available to the model
  ([mock MCP servers](https://code.claude.com/docs/en/plugin-evals#mock-mcp-servers)),
  so an op that connection does not list is reached as a plugin session
  reaches it, through `loom_op {op, arguments}`.
  - `loom_op` answers with `mocks/loom/fixtures/<op>.json`, the file named
    for the call's `op`: `help`, `working_memory.set`,
    `working_memory.append`, `knowledge.upsert`, `knowledge.add`,
    `memory.pin`, `memory.list`, `context.pack`, `namespace.validate`, and
    the three reads the `help` reply lists, `memory.record.query`,
    `task.list` and `task.get`, which answer as an empty namespace does. A
    call for an op with no file answers an error that ends in
    `no such fixture`.
  - Each reply is a valid instance of its op's output model
    (`server/<domain>/api/models_*.py`, named by the op in
    `server/operations/registry.py`; for `loom_search`, the synthetic tool's
    structured content in `server/transport/`; for `help`, the catalog of
    `server/transport/mcp_op.py`). `tests/unit/test_plugin_eval_mocks.py`
    validates every one.
  - A fixture is served as written: it holds no `{{input.…}}` and cannot
    repeat an argument of the call. A working-memory reply names the op's
    default block, `scratchpad`, whatever `block_key` the call gave.
  - `mocks/loom/_tools.json` is a saved `tools/list` response
    ([mock files](https://code.claude.com/docs/en/plugin-evals#mock-files)):
    it gives each mocked tool the name, description and input schema the
    plugin's connection lists for it.
    `python scripts/codegen/plugin_eval_tools.py` rewrites the file after a
    change to a mocked tool's description or input model and refuses a mock
    for a tool that connection does not list; `make lint` and
    `tests/unit/test_plugin_eval_tools.py` fail on a stale one.
- **What a run's session is.** A case runs in the session a plugin user has,
  with fixed replies in place of the server.
  - Its loom tools are the six above. The `loom_code_*` tools of the plugin's
    connection have no mock, so the session does not have them.
  - The plugin's hooks run in it. Each case's `scaffold.sh`, named in its
    `case.yaml`, sources `session.sh`, which saves a placeholder credential
    to `.loom/config.json` in the run's temporary home. With no saved
    credential the session-start hook tries a sign-up and tells the model
    `Loom: no credential and sign-up at http://localhost:7777 failed; hooks stay silent this session.`
    A script run by hand writes to that shell's home: where
    `.loom/config.json` there holds anything but the placeholder, or a
    `.loom/token` file is there, `session.sh` writes nothing and exits
    non-zero.
  - A case can pass its session only `EVAL_*` variables, which the hooks do
    not read, so they send to their default address,
    `http://localhost:7777`. `session.sh` exits non-zero with a message
    while something accepts connections there, and the run scores 0 with a
    `scaffold failed` error: stop a local server before a run.
  - The alert case's script also copies
    `bench/skill_eval/tasks/fixtures/sre_case_4711_model.json` to the same
    path in the run's workspace, where its prompt tells the model to read it.
  - A reply does not reflect an earlier write. After a `memory.set`,
    `loom_search` still abstains and `loom_memory_get` still answers
    `found: false`; `working_memory.get` has no fixture for that reason.
- **Determinism.** Mocks and graders are fixed; the model is not, so a run
  takes `--runs 3 --threshold 1.0`.
- **Owner.** The plugin's maintainers; a change to a skill's write guidance
  runs this suite.

## Running

```
claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-memory --runs 3 --threshold 1.0 --json evals-result.json

claude plugin eval integrations/claude-code-plugin --trust-plugin --no-publish --scaffold \
  --tag loom-mentor --runs 3 --threshold 1.0 --json mentor-evals-result.json
```

The first command runs the `loom-memory` cases and the second the
`loom-mentor` cases. `--scaffold` runs each case's scaffold script
([seed the workspace](https://code.claude.com/docs/en/plugin-evals#seed-the-workspace-or-conversation)):
without it a session starts with no saved credential and the alert case's
file is not in the workspace. With it a run refuses to start while a server
answers on port 7777 of this machine.

`--tag` keeps the cases that carry the tag and `--case`
filters by name glob (`--case sre_alert_investigation`), as
[the eval documentation](https://code.claude.com/docs/en/plugin-evals#choose-what-to-evaluate)
describes. A filter that matches no case prints `No eval cases found` and
still writes the `--json` file: that run graded nothing.
`--ablation with-without` (the default when the plugin resolves) reports how
often the same prompt without the plugin trips the same graders.

The second layer grades the namespace itself (`bench/skill_eval.py`). With
real servers (`--mocks off --allow-real-servers --allow-tools
"mcp__plugin_loom_loom__*"`, a writer token in `LOOM_API_KEY`, and no
`--scaffold`, whose scripts refuse where a server answers) the agent
writes to the case's namespace; then
`python bench/skill_eval.py --task <case> --runner manual --audit-only`
runs `namespace.audit` over it and applies the pass rule (0 criticals, ≤ 1
warning) plus the shape counters. In such a run the alert case cannot read
its model file, which only its scaffold script copies into the workspace.
The eval framework has no script grader,
so this step is a second command, not a grader file. The offline replay of
both layers is `tests/unit/test_skill_eval.py`.
