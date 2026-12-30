---
title: Switch between Claude Code and Codex without re-explaining everything
description: Point Claude Code and Codex at one ClickHouse Loom server. The brief one client saves is what the other reads when you ask.
---

# Switch between Claude Code and Codex without re-explaining everything

Point Claude Code and Codex at one ClickHouse Loom server, and the brief one client saves is what the other reads when you ask. Each plugin writes a working-memory note after each turn and a session brief at compaction and session end, and the note stays with that client.

People hit this "every time I switch, the new tool starts blank and I have to re-explain everything", often "after hitting a usage limit". The blank start is the other client's own context. ClickHouse Loom does not copy one client's chat into the other. It stores the note and the brief, and the next client reads the brief.

## What each client writes

| What you keep                                  | Where                                          | Written by                                                             | What the other client gets                                                                                         |
| ---------------------------------------------- | ---------------------------------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| Goal, branch, last check, last reply           | Working-memory note, block `session:<project>` | Claude Code and Codex plugins, after each turn and before a compaction | Nothing at session start. The note belongs to one agent label (`LOOM_AGENT`, `claude-code` or `codex` by default). |
| Goal, status, decisions, dead ends, next steps | Session brief, key `auto/<project>/<branch>`   | The plugins at compaction and session end                              | The brief, when you ask for it. A new session does not load it on its own.                                         |

The table is the short form of [where each piece goes](../features/plans-and-handoffs.md#where-each-piece-goes). Automatic brief saves run only while the namespace records conversations. A save you ask for is stored either way. `LOOM_WORKING_MEMORY=off` stops the note. `LOOM_SESSION_BRIEF=off` stops the brief.

## Set both clients up

The hooks that write the note and the brief ship with the plugins. `loom install` writes an MCP entry and does not install those hooks.

Use one server URL and a writer token for the same namespace.

```bash
claude plugin marketplace add ClickHouse/loom
claude plugin install clickhouse-loom@loom \
  --config "server_url=https://loom.example.com/mcp?toolset=coding&schema_profile=plugin" \
  --config token=<writer JWT>
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Codex runs the hooks only after you trust them ([approve the hooks](../features/integrations/codex.md#approve-the-hooks)). Full install steps: [Claude Code](../features/integrations/claude-code.md#install), [Codex](../features/integrations/codex.md#install).

Without the plugin, the same token and server are:

```bash
loom install --client claude-code --server-url https://loom.example.com --token "$LOOM_API_KEY"
loom install --client codex --server-url https://loom.example.com --token "$LOOM_API_KEY"
```

That shares the MCP tools. It does not write the note or the brief.

## What the second tool sees

Load the brief with the `loom-session` skill, or open it on the dashboard's Conversations page. Its sections are the goal, status, the last check (`verification`), decisions, dead ends, and next steps. `loom: work <name>` binds the session to a workstream brief at `work/<name>` and gives that brief with the next prompt.

The working-memory note is not in that read. It holds the goal, the branch, the last check and the last reply for the client that wrote it, in at most 3,000 characters. The other client's primer does not show it.

`LOOM_SESSION_BRIEF_PRIMER=on` adds a primer line that names up to three saved briefs. It does not paste the brief.

## Hand the work to a teammate

1. Commit and push what they need.
2. Save the brief under a key they will recognise, such as `handoff/ledger-move`, with the `loom-session` skill. A `session.brief_save` of your own needs `head_sha`, the full commit, before the dashboard offers a link.
3. On the Conversations page, open the brief, select the revision and choose **Copy handoff link**.
4. The teammate, with viewer access to the namespace, opens the link and chooses **Copy restore prompt**.

The link pins one revision. [Hand work to a teammate](../features/plans-and-handoffs.md#hand-work-to-a-teammate).

## Cursor

Cursor reads the same memory and the same code index over MCP. The Cursor plugin has no hooks, so it does not write the working-memory note or the session brief. `loom install --client cursor` can add a code hook and, if you choose it, a `sessionEnd` transcript capture. Neither of those is the note or the brief.

Before you leave Cursor, ask it to call `session.brief_save` through `loom_op`. The `coding` toolset routes that op through `loom_op`. The next Claude Code or Codex session then loads that brief the same way as one the plugins saved.

[Cursor](../features/integrations/cursor.md). [Shared memory for Claude Code, Codex and Cursor](shared-memory-claude-code-codex-cursor.md).

## What it does not do yet

ClickHouse Loom does not put the other client's working-memory note into the session-start primer, and it does not load the brief until you ask. Cursor does not write the note or the brief on its own. There is no automatic handoff when you switch away from Cursor.

## Related

- [Plans and handoffs](../features/plans-and-handoffs.md)
- [Keep a hard constraint through context compaction](survive-context-compaction.md)
- [Shared memory for Claude Code, Codex and Cursor](shared-memory-claude-code-codex-cursor.md)
