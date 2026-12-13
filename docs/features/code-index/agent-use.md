# Agent use of the code index

A coding agent reaches the code index in two ways: it calls a code op itself, or its code hook checks a local file read or search before the agent runs it and answers it from the index when it can. Loom records both, with the session, the client and the person behind each call. This page covers what a code hook records, which clients have one, and how to turn recording off. How the server stamps, stores and erases these rows is in [agent-use telemetry](../../architecture/agent-use-telemetry.md).

## What a code hook records

A code hook posts one event per local read or search it checked to [`code.hook_events`](../../reference/operations/code.md#codehook_events), up to 200 events of one session at a time. An event holds what the hook decided and the call it decided about, never file content:

| Field                                      | Holds                                                                                                                             |
| ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| `tool`                                     | the agent's tool, such as `Read` or `Grep`; a shell call names its program, as `Bash:cat`                                         |
| `path`, `start_line`, `end_line`           | the repository-relative path read or searched, and the line span of a ranged read                                                 |
| `pattern`                                  | the search pattern, with secrets redacted by the hook                                                                             |
| `decision`, `reason`                       | `answered` from the index; `ran_locally`, and why; `no_full_answer`, and why the index had none; or `observed`, a call not judged |
| `tokens`, `answer_tokens`                  | estimated tokens of the local result, and of the answer the hook gave instead                                                     |
| `follow`, `follows_event`, `follows_trace` | what the agent did after an answer: `followed` it, `worked_around` it, `re_ran` the call, or `fell_back` after an MCP answer      |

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

| Client              | Code hook    | Calls refused                                                          | Calls observed only | MCP calls attributed           | Versions checked |
| ------------------- | ------------ | ---------------------------------------------------------------------- | ------------------- | ------------------------------ | ---------------- |
| Claude Code         | yes          | `Read`, `Grep`, `Bash`                                                 | —                   | client and session             | —                |
| Codex               | yes          | `Bash`                                                                 | —                   | client; session not attributed | 0.177.3          |
| Cursor (Grok Build) | experimental | `Shell`, `Grep`                                                        | `Read`              | client; session not attributed | 3.32.10          |
| GitHub Copilot CLI  | experimental | `view`, `grep`, `rg`, `bash`                                           | —                   | client; session not attributed | 1.0.125          |
| Gemini CLI          | experimental | `read_file`, `grep_search`, `search_file_content`, `run_shell_command` | —                   | client; session not attributed | 0.73.0           |
| OpenCode            | experimental | `read`, `grep`, `shell`                                                | —                   | client; session not attributed | 2.5.1            |

<!-- client-table:end -->

"Calls refused" are the tools whose calls the hook can answer from the index in place of the local call. "Calls observed only" are recorded and never refused. "MCP calls attributed" says what the server learns of a code op the agent calls over MCP: the client and the session, or the client alone, whose calls then have no session. "Versions checked" are the client versions the hook was tested against.

## Turning it off

| Switch                              | Who sets it               | What it stops                                                                                               |
| ----------------------------------- | ------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `LOOM_SHUNT_REPORT=off`             | a developer, for a hook   | the hook's events; an MCP lookup is then not tied to the session, so lookups are still stored, unattributed |
| `LOOM_CODE_SHUNT=off`               | a developer, for a hook   | the hook answering from the index; it still records the reads it checked, with reason `shunt_off`           |
| `LOOM_CODE_TRACE_LOG_ENABLED=false` | the operator, server-wide | recording code lookups and hook events for the whole deployment                                             |

## Related

- [Agent-use telemetry](../../architecture/agent-use-telemetry.md)
- [Code operations](operations.md)
- [Retention and erasure](../memory/retention-and-erasure.md)
- [Operations reference: code](../../reference/operations/code.md)
