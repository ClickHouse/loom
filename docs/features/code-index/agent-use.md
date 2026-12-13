# Agent use of the code index

A coding agent reaches the code index in two ways: it calls a code op itself, or its code hook checks a local file read or search before the agent runs it and answers it from the index when it can. Loom records each code op call with the client and the person behind it, and with the session when the call names one. A code hook that records its decisions posts them to `code.hook_events`, which stores each one with its session, client and person. This page covers what a hook event holds, which clients have a code hook, the adoption report built from those records, and how to turn recording off. How the server stamps, stores and erases these rows is in [agent-use telemetry](../../architecture/agent-use-telemetry.md).

## What a code hook records

A code hook that records its decisions posts one event per checked read or search to [`code.hook_events`](../../reference/operations/code.md#codehook_events), up to 200 events of one session at a time. An event holds what the hook decided and the call it decided about, never file content:

| Field           | Holds                                                                                                                                                                | Rule                                                                                                                                                  |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `event_id`      | the event's id, made by the hook                                                                                                                                     | required: 20 lowercase hex digits, 12 of the time in milliseconds then 8 random; once per batch                                                       |
| `ts_ms`         | when the hook judged the call, in Unix milliseconds                                                                                                                  | required: from 30 days before to 10 minutes after the server's clock                                                                                  |
| `tool`          | the agent's tool, such as `Read` or `Grep`; a shell call names its program, as `Bash:cat`                                                                            | required: 1 to 32 ASCII letters or `_`, or `Bash:` or `Shell:` and a program name: a lowercase letter, then up to 23 lowercase letters, digits or `-` |
| `path`          | the repository-relative path read or searched                                                                                                                        | up to 1,024 characters, with no leading `/`, `~` or `\`, drive letter, `..` segment or control character; a leading `./` is dropped                   |
| `start_line`    | the first line of a ranged read                                                                                                                                      | 0 or more                                                                                                                                             |
| `end_line`      | the last line of a ranged read                                                                                                                                       | 0 or more; when not 0, not before `start_line`                                                                                                        |
| `pattern`       | the search pattern, with secrets redacted by the hook                                                                                                                | up to 256 characters                                                                                                                                  |
| `decision`      | `answered` from the index; `ran_locally`; `no_full_answer`, the index had none; or `observed`, a call not judged                                                     | required: one of the four                                                                                                                             |
| `reason`        | why the call ran locally, why the index had no full answer, or why it was only observed                                                                              | one of the decision's reasons, listed below                                                                                                           |
| `tokens`        | estimated tokens of the local result replaced or read                                                                                                                | 0 to 50,000,000                                                                                                                                       |
| `answer_tokens` | estimated tokens of the answer the hook gave instead                                                                                                                 | 0 to 1,000,000                                                                                                                                        |
| `answer_op`     | the code op that produced the answer                                                                                                                                 | up to 64 characters                                                                                                                                   |
| `answer_tool`   | the op the answer told the agent to call next                                                                                                                        | up to 64 characters                                                                                                                                   |
| `as_of_commit`  | the indexed commit the answer was read at                                                                                                                            | 40 lowercase hex digits                                                                                                                               |
| `base_commit`   | the merge base the hook diffed against, when the checkout lacks the indexed commit                                                                                   | 40 lowercase hex digits                                                                                                                               |
| `follow`        | what the agent did after an answer: `followed` it, `worked_around` it, `re_ran` the call, or `fell_back` after an MCP answer; `none` when the call follows no answer | one of the five; any but `none` needs exactly one of `follows_event` and `follows_trace`, and `none` neither                                          |
| `follows_event` | the `event_id` of the hook answer this call follows                                                                                                                  | an `event_id`                                                                                                                                         |
| `follows_trace` | the `trace_run_id` of the MCP answer this call follows                                                                                                               | up to 64 characters                                                                                                                                   |
| `trace_run_id`  | the answer op's trace id, for an answered call                                                                                                                       | up to 64 characters                                                                                                                                   |

Only `event_id`, `ts_ms`, `tool` and `decision` are required. A text field left out is `''`, a number 0, and `follow` is `none`.

| Decision         | Reasons                                                                                                                                                                                                                                                                                                                                       |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `answered`       | `''` only                                                                                                                                                                                                                                                                                                                                     |
| `ran_locally`    | `modified`, `untracked`, `targeted_span`, `under_max_lines`, `not_indexed`, `binary`, `single_file_grep`, `file_grep_lines`, `tree_content_grep`, `file_list_grep`, `compound_command`, `cap_spent`, `symbol_grep_spent`, `budget_unrecorded`, `changed_since_index`, `index_base_unknown`, `base_diff_capped`, `repeat_allowed`, `shunt_off` |
| `no_full_answer` | `index_timeout`, `index_empty`, `index_partial`, `index_ambiguous`, `index_error`                                                                                                                                                                                                                                                             |
| `observed`       | `refusal_unverified`, `tool_follow`                                                                                                                                                                                                                                                                                                           |

The server adds the session the request names, the client, and the principal of the token (`actor`), which no request body can set. On a restricted namespace it stores the path and the pattern as digests; elsewhere a pattern that still reads as a secret is stored as its digest. Rows are kept for 180 days, and a namespace or user erasure deletes them ([retention and erasure](../memory/retention-and-erasure.md)).

Each event is kept or dropped on its own, and the reply counts both:

| Dropped as       | When                                                                                |
| ---------------- | ----------------------------------------------------------------------------------- |
| `invalid`        | a field breaks its rule, the path is not repository-relative, or the id is repeated |
| `unknown_reason` | the reason is not one of the decision's reasons                                     |
| `stale_ts`       | the event is more than 30 days old                                                  |
| `future_ts`      | the event is more than 10 minutes ahead of the server's clock                       |
| `log_off`        | the deployment records no code calls (`LOOM_CODE_TRACE_LOG_ENABLED=false`)          |

A batch posted again, after a reply that did not arrive, stores each event once.

## Clients with a code hook

The Claude Code and Codex hooks ship with the Loom plugin.

<!-- client-table:start -->

| Client      | Code hook | Calls refused          | Calls observed only | MCP calls attributed           | Versions checked |
| ----------- | --------- | ---------------------- | ------------------- | ------------------------------ | ---------------- |
| Claude Code | yes       | `Read`, `Grep`, `Bash` | —                   | client and session             | —                |
| Codex       | yes       | `Bash`                 | —                   | client; session not attributed | 0.177.3          |

<!-- client-table:end -->

"Calls refused" are the tools whose calls the hook can answer from the index in place of the local call. "Calls observed only" are recorded and never refused. "MCP calls attributed" says what the server learns of a code op the agent calls over MCP: the client and the session, or the client alone, whose calls then have no session. "Versions checked" are the client versions the hook was tested against.

## The adoption report

[`code.agent_use`](../../reference/operations/code.md#codeagent_use) reports how coding agents used the code index, per repository, client and ISO week (UTC). It is served over HTTP and the SDKs (`POST /v1/code.agent_use`), not as an MCP tool. Any reader of a repository can read its report: it holds counts, never a session id or a person.

| Scope              | Request                                 | Covers                                                                                    |
| ------------------ | --------------------------------------- | ----------------------------------------------------------------------------------------- |
| One repository     | `namespace`, any branch namespace of it | every indexed branch of the repository that you can read                                  |
| One branch         | `namespace` and `branch`                | that branch alone                                                                         |
| A repository group | `repo_group`                            | the repositories of the group's members; a group with a member you cannot read is refused |
| Every repository   | neither                                 | every repository you can read, the 50 most active first                                   |

`since_days` (1 to 180, default 28) sets the window and `client` narrows the report to one client. A namespace you cannot read gives an empty report, never a refusal.

An SDK `Agent` sends its own namespace with every call. For a group or every repository, blank it, or the request names that namespace:

```python
await agent.client.code.agent_use({"namespace": "", "repo_group": "core"})
await agent.client.code.agent_use({"namespace": ""})
```

Each row counts one repository, client and week. `totals` sums each client's rows, and counts each of its sessions once across repositories and weeks:

| Field                                                   | Counts                                                                                                                  |
| ------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `checked`                                               | local reads and searches a code hook checked; a call of the op an answer named is not one                               |
| `eligible`                                              | `answered` plus `no_full_answer`: the calls the index could have answered                                               |
| `answered`, `ran_locally`, `no_full_answer`, `observed` | the calls by decision; `ran_locally_reasons` and `no_full_answer_reasons` say why, with the tokens of the local results |
| `outcomes`                                              | answers by what the agent did next: `followed`, `worked_around`, `re_ran` or `none`                                     |
| `tokens_saved_net`                                      | estimated tokens the answers saved, net of their size and of the reads that followed them; `null` when not measured     |
| `sessions`                                              | sessions with a hook event or a code call                                                                               |
| `mcp`                                                   | the code ops the agent called itself, and the MCP answers a local read followed or a grep fell back from                |
| `new_ops`                                               | the agent's own calls of `code.rename_plan`, `code.diagram`, and `code.read` on a directory                             |

An answer is `followed` when the agent read the answered path within 10 minutes or called the op the answer named, `worked_around` when it read the path another way, and `re_ran` when it ran the refused call again; the strongest of these counts. `top_paths` lists up to 20 answered paths that agents re-ran or worked around most, and never a restricted namespace's path.

The net saving of an answer is the local result it replaced, less the answer's size and the reads that followed it, floored at 0. An answer the agent re-ran or worked around counts minus its size, and a grep answer counts 0, since the size of a grep's local output is unknown. A total can therefore be negative. `method` states the rule with how tokens are estimated. A client whose refusals Loom has not verified reach the model, such as an experimental client or an older plugin, shows "not measured" (`null`): its agent may have read the file anyway.

`notes` say what the counts leave out and the next step: a client that calls the index over MCP with no code hook (`mcp_without_hook`), events from a plugin too old to name its client (`client_unknown_events`), the first day the scope has data (`data_starts`), a client whose support is experimental (`client_experimental`), a figure not measured (`savings_not_measured`, `follow_by_tool_unmeasured`), or repositories left out of an org-wide report (`repositories_truncated`); `no_hook_events` and `trace_log_off` also appear beside rows, and `no_own_sessions` says none of your own sessions are in the window when you see only your own. An empty report names why in `empty_reason`:

| `empty_reason`             | Meaning                                                                    |
| -------------------------- | -------------------------------------------------------------------------- |
| `trace_log_off`            | the deployment records no code calls (`LOOM_CODE_TRACE_LOG_ENABLED=false`) |
| `no_readable_repositories` | the scope holds no code repository you can read                            |
| `no_hook_events`           | no code hook event or code call in the window                              |

`sessions_visible` says whose sessions the scope shows you: everyone's when you maintain every repository in it (admin on each namespace), else your own. A report is cached for 60 seconds. A scope too large to report within the op's latency budget (3 seconds by default) answers 422 `SCOPE_TOO_LARGE`, which names how to narrow it: fewer days, one branch or one client.

## Turning it off

The operator turns recording off for the whole deployment with `LOOM_CODE_TRACE_LOG_ENABLED=false`: the server then records no code lookups and stores no hook event, and `code.hook_events` answers with every event it was sent dropped as `log_off`.

## Related

- [Agent-use telemetry](../../architecture/agent-use-telemetry.md)
- [Code operations](operations.md)
- [Retention and erasure](../memory/retention-and-erasure.md)
- [Operations reference: code](../../reference/operations/code.md)
