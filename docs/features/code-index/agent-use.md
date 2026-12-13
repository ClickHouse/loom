# Agent use of the code index

A coding agent reaches the code index in two ways: it calls a code op itself, or its code hook checks a local file read or search before the agent runs it and answers it from the index when it can. Loom records each code op call with the client and the person behind it, and with the session when the call names one. A code hook that records its decisions posts them to `code.hook_events`, which stores each one with its session, client and person. This page covers what a hook event holds, which clients have a code hook, and how to turn recording off. How the server stamps, stores and erases these rows is in [agent-use telemetry](../../architecture/agent-use-telemetry.md).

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

## Turning it off

The operator turns recording off for the whole deployment with `LOOM_CODE_TRACE_LOG_ENABLED=false`: the server then records no code lookups and stores no hook event, and `code.hook_events` answers with every event it was sent dropped as `log_off`.

## Related

- [Agent-use telemetry](../../architecture/agent-use-telemetry.md)
- [Code operations](operations.md)
- [Retention and erasure](../memory/retention-and-erasure.md)
- [Operations reference: code](../../reference/operations/code.md)
