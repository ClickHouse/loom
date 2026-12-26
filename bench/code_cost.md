# Compare code-assistant session costs

Use the saved rows to check the accounting without an index or provider.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_cost.py timeline
.venv/bin/python -m pytest -q bench/test_code_cost.py
```

The timeline reader keeps matched valid attempts with neither arm set aside.
It reports the number excluded. A task and repetition identify one pair.
The historical arms measure the full setup. These rows cannot establish the
effect of pointers alone. Missing amounts stay unknown. Each median names its
coverage. A pooled bill needs every price. The median relative change excludes
zero denominators. The dearer count includes them. Client cost per solve divides
spend on **all graded attempts**, including failures, by the number solved.
Server model charges stay separate. Indexing and hosting are outside the bill.

## Capture a comparison

The [paired launcher](code_launch.md) runs the native clients, grades their
patches and joins receipts to invoices. The commands below accept saved
receipts without starting a client.

Freeze the graded tasks, long and multi-file flags, checkout and index revision,
model, client, cache policy, instructions outside the treatment and test oracle.
Use the same fresh session and grading procedure in each arm. Randomize order
within pairs. Keep timeouts, failures and sessions with no tool calls. Use the
existing issue-fix grader for both arms. The reader never starts an agent.

| Arm | Setup                                                 | Contrast                                             |
| --- | ----------------------------------------------------- | ---------------------------------------------------- |
| A   | Plain client                                          | Baseline                                             |
| B   | Code tools on demand, no hooks                        | B against A measures availability                    |
| C   | Same listing plus automatic pointers                  | C against B measures pointers                        |
| D   | Full plugin                                           | D against C measures the remaining features together |
| E   | Optional read-only server with its usual instructions | E against A                                          |
| F   | Pinned candidate                                      | F against the preselected baseline                   |

Save the client's event stream privately. For each attempt, make one context
file. Set `resolved` from the grader, or null when ungraded. Use stable identifiers
for the controls, not prompt text or credentials. Use the measured hook list,
including `pointer` when that hook ran, and its actual delivery count. Leave
unknown numbers null. For E and F, use the complete MCP server prefix such as
`mcp__second__` in `tool_prefix`. A listed tool needs a name after that prefix.
The full name can contain up to 160 ASCII letters, digits, underscores, dots
and hyphens. A call requires a positive integer count in `tool_calls`.
`external_tool_sessions` counts complete streams with a call to such a tool.
A malformed prefix or a missing valid listing leaves the treatment unverified
and the charges in the report.

```json
{
  "task": "cart",
  "repetition": 1,
  "arm": "C",
  "model": "m",
  "client": "c",
  "revision": "r",
  "version": "v",
  "cache_policy": "cold",
  "instructions": "i",
  "oracle": "o",
  "long": false,
  "known_site": true,
  "multi_file": true,
  "resolved": false,
  "wall_seconds": 42,
  "first_correct_seconds": null,
  "hooks": ["pointer"],
  "pointers_delivered": 1,
  "server_dollars": null,
  "schema_tokens_estimate": null,
  "hook_tokens_estimate": null,
  "spans": [
    {
      "kind": "delivered",
      "repo": "r",
      "revision": "r",
      "blob": "b",
      "path": "cart.py",
      "start": 4,
      "end": 9
    },
    {
      "kind": "read",
      "repo": "r",
      "revision": "r",
      "blob": "b",
      "path": "cart.py",
      "start": 8,
      "end": 10
    }
  ]
}
```

Supply chronological one-based inclusive spans from actual delivery and local
read events. Leave `spans` absent if unavailable. A local read overlapping an
earlier answer counts once for the same repository, revision, file and blob.
Add `{"kind":"reset"}` to clear earlier delivery on a context reset.
An overlap alone cannot tell whether the client required the local read.
Enter time to the first correct location only from a timestamped match to the
oracle. The result event supplies token counts and the client bill. Estimates
of listing and hook size stay separate from that usage.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_cost.py receipt stream.jsonl context.json >> receipts.jsonl
PYTHONPATH=$PWD .venv/bin/python bench/code_cost.py compare receipts.jsonl B C
```

Inspect the tool listing and calls in each receipt. The report flags incomplete
evidence or an unexpected setup under `treatment`. A clean check covers the
observed fields only. Check tool permissions, the hook configuration and the
frozen controls separately before publishing. A pointer can legitimately deliver
nothing. A connected server can receive no calls. Both sessions count.

Set `known_site` before the run. It means that the task gives the file and line or symbol.
Leave it null if the task was never classified. A missing classification has its own group.
Repeat the same task flags, revision, instructions and oracle for each repetition.
A malformed event marks the stream incomplete. Any price in a complete result still counts.
Use a single client stream for each receipt. Concatenating streams would drop earlier charges.
For B and C, load only the code tools and keep both listings and versions identical.
The two arms use no plugin. C installs the pointer hook separately.
Arm E runs without Loom tools, its plugin or its pointer hook. The candidate
in F may combine features. A malformed tool listing or token count marks the
trace incomplete and leaves the affected field unknown. A valid price still counts.
