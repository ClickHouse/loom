---
title: Keep a hard constraint through context compaction
description: Save a constraint in the words you wrote, let the Claude Code and Codex plugins store the session before the window is folded, and read that state back from Loom on the next turn.
---

# Keep a hard constraint through context compaction

Save a constraint in the words you wrote, let the Claude Code or Codex plugin store the
session before a compaction, and read that state back from Loom on the next turn.
ClickHouse Loom is the open-source, self-hosted server those plugins talk to. This page
is the sequence. The switches, the hook table and the memory planes are on the feature
pages linked below.

The plugin's memory plane has to be on, and the token has to be able to write the
namespace. In Codex the switches apply once the hooks are
[approved](../features/integrations/codex.md#approve-the-hooks).

## Save the constraint before the window is folded

Type the switch as the first line of a prompt. The same two forms work in Claude Code
and in Codex ([off the record](../features/integrations/claude-code.md#off-the-record)).

| What you type             | What is stored                                                                                                                                     |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom: save "<sentence>"` | That sentence, up to 2,000 characters, as one memory you said. One `memory.set`, no model call. The answer names the key and the sentence's start. |
| `loom: save`              | The turns since the last hand-off, sent now, and the session brief moved with them. The next prompt says what was kept.                            |

```text
loom: save "Keep row ids stable across this migration."
```

`loom: save` with more text on its line that is not one quoted sentence is refused, and
the answer says how to type it. A quoted sentence runs from the first quote to the last,
in straight or curly quotes. In Claude Code a prompt that starts with a quoted save does
not run the lines after it. In Codex the agent is told not to carry those lines out.
Send them again without the save line.

`/clickhouse-loom:loom-switch <switch>` in Claude Code and `$loom-switch <switch>` in
Codex run the same switch.

The quoted form stores the sentence you wrote. A fact a later write must not replace is
a pinned fact, which this switch does not set: `memory.set` with `pinned: true`, or
`memory.pin`, the same write. A close write against a pinned peer of its own scope is
refused with 409 `PINNED_CONFLICT`
([pinned facts](../features/memory/conflicts-and-refusal.md#pinned-facts)).

Off the record, with no token, or with the memory plane off, a save stores nothing.
`LOOM_SESSION_MEMORY=off` stops the turn hand-off. It does not stop the quoted form.

## What PreCompact stores

Before the window is folded, both plugins run the same five scripts.

Claude Code's `PreCompact` entry is `hooks/loom-record.mjs`. That launcher runs the
scripts in the hook and returns when they have, so the working-memory note is written
before the primer that follows the compaction reads it
([what the hooks do](../features/integrations/claude-code.md#what-the-hooks-do)).

Codex's `PreCompact` entry in `integrations/codex-plugin/hooks/hooks.json` starts each
script as its own hook, with `codex` as the client argument. `loom-record.mjs` is the
Claude Code launcher:

| Script                    | What it does at `PreCompact`                                                                                                                                                                                                                                                                                                                 |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom-working-memory.mjs` | Writes the project's working-memory note, block `session:<project>`: the goal (the first prompt), `git status --short --branch`, the files edited, the last check and its result, and the last reply. One `working_memory.set`. The note is a bookmark ([working memory](../features/memory/working-memory-and-profiles.md#working-memory)). |
| `loom-session-memory.mjs` | Hands the turns since the last window to `memory.set_from_messages` with `defer=true`. The server extracts the facts and writes the session summary. The hook does not wait for that extraction.                                                                                                                                             |
| `loom-session-brief.mjs`  | Revises the session brief from the transcript since the last save (`session.brief_save`). The key is the session's workstream `work/<name>` when one is bound, otherwise `auto/<project>/<branch>`.                                                                                                                                          |
| `loom-capture.mjs`        | Calls `observe.crystallize` for the session, with reason `pre_compact`.                                                                                                                                                                                                                                                                      |
| `loom-file-context.mjs`   | Stores nothing. It forgets which files this session already showed, so the next read of a file asks `memory.for_file` again.                                                                                                                                                                                                                 |

A session that is off the record sends none of this. `LOOM_WORKING_MEMORY=off`,
`LOOM_SESSION_MEMORY=off` and `LOOM_SESSION_BRIEF=off` stop their scripts. In `code`
mode the hooks write no working-memory note, no session memory and no brief
([modes](../features/integrations/claude-code.md#modes)).

The session-memory and brief posts go out through a detached flusher. The hook moves
its cursor first. The flusher puts the cursor back when the server refused the post or
could not be reached, so the next save retries it. A post with no answer in time is not
sent again.

A Claude Code transcript row with `isCompactSummary` is stored on the brief as the
client's compaction summary, up to 15,000 characters. Codex rollout rows
(`response_item`) become the brief's asks, replies, edits and commands. With no
parseable transcript, the brief is the turn journal's prompts and replies.

## What the next turn reads

After the compaction, SessionStart runs again and prints one primer. Claude Code sends
that start with `source: "compact"`. Codex's SessionStart matcher is
`startup|resume|clear|compact|fork`, and the primer is printed to stdout, which Codex
adds as developer context. Both run `hooks/loom-session-start.mjs`.

The primer is one `context.pack`. Working memory is rendered first and the profile
second, ahead of the sections that depend on a query
([how `context.pack` loads them](../features/memory/working-memory-and-profiles.md#how-contextpack-loads-them)).
A compacted session continues the conversation, so the pack searches stored memory. The
query is `Resume work on <project>. Recent decisions, conventions, open issues,
recurring errors.`, with `<project>` the checkout's project name, and `top_k` 5. A new
or cleared conversation whose prompts get recall lists the namespace's pinned rows and
then its newest, five at most, and runs no search in the primer. A new or cleared
conversation on another branch than the working-memory note names is not given that
note.

A sentence stored with `loom: save "<sentence>"` is the memory row the answer named.
`memory.get` on that key returns the sentence. A later prompt's recall
(`loom-prompt-recall.mjs`, `LOOM_PROMPT_RECALL=first` by default) returns the row when
the prompt matches it. The primer's search returns it when the row is one of the five
that search keeps.

`session.brief_get` with `full=true` appends the brief's stored compaction summary below
the brief. The `loom-session` skill restores the brief with that summary. The primer's
query is the project resume line. `LOOM_SESSION_BRIEF_PRIMER=on` adds a primer line that
names saved briefs. The brief itself loads when you ask for it.

## Other clients

Cursor, OpenCode and the other clients in
[MCP clients](../features/integrations/mcp-clients.md) have no `PreCompact` hook. A row
these hooks store is readable from any client on the same namespace. OpenCode connects
with `loom install --client opencode`.

## Related

- [Working memory and profiles](../features/memory/working-memory-and-profiles.md)
- [Conflicts and refusal](../features/memory/conflicts-and-refusal.md#pinned-facts)
- [Claude Code plugin](../features/integrations/claude-code.md#what-the-hooks-do)
- [Codex plugin](../features/integrations/codex.md#what-differs-from-claude-code)
