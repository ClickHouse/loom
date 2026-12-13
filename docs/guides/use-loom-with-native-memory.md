---
title: Use Loom with Claude Code auto memory or Codex memories
description: What the Loom plugin says when Claude Code auto memory or Codex memories keep notes beside Loom, how to keep both, and how to switch native memory off.
---

# Use Loom with Claude Code auto memory or Codex memories

Claude Code's auto memory and Codex's memories keep notes on your machine, in files only
that client reads. Loom holds the facts your teammates and your other tools share. The
Loom plugin reads which native memory is on and how many notes it holds, says so once,
and leaves the choice to you: keep both, or switch native memory off. The plugin never
changes the client's settings or its notes.

## What session start shows

Where the memory plane runs and native memory is on with notes, session start shows you
one notice, for example:

```text
Loom: Claude Code auto memory keeps 12 notes for this project beside Loom. To switch it off, set "autoMemoryEnabled": false in ~/.claude/settings.json. How-to: https://loom.clickhouse.com/docs/guides/use-loom-with-native-memory
```

The agent gets a line in its needs-attention section, once a week and sooner when the
count rises:

```text
12 Claude Code auto memory notes for this project sit beside Loom; if asked where memories go, explain, but never change that setting.
```

The notice shows once for each memory folder on the machine, whichever Loom namespace
the session uses, and again when native memory is newly turned on. A note written while
settings say native memory is off shows it once more, worded "was written … although
settings say off". Codex counts the rollout summaries of its memories, which cover all
projects.

`/clickhouse-loom:loom-status` (Codex: `$loom-status`) and `loom doctor --client` show
the same state on a `native memory` row: on or off, what decided it, the folder and the
count. Under Claude Code both read the settings of the directory the session started in,
also after the agent changed directory. [Limits](#limits) names where the two rows differ.

## Keep both

To keep native memory beside Loom and stop the line and the notice, set any one of:

- the Claude Code plugin option `native_memory` to `both`
  (`claude plugin install clickhouse-loom@loom --config native_memory=both`);
- `LOOM_NATIVE_MEMORY=both` in the environment the client starts in;
- `"native_memory": "both"` in `~/.loom/config.json`, which Codex reads too.

From then on, session start shows no line about native memory. It shows the notice once
more if native memory is later newly turned on, or a note is written while settings say
it is off. `loom-status` adds `native_memory=both keeps session start
quiet about it` to its row. `loom doctor --client` runs in your shell, where the plugin
option never arrives, so it reads only `LOOM_NATIVE_MEMORY` and `~/.loom/config.json`.

## Switch native memory off

The notice names the place that turned native memory on:

- **A settings file.** Set `"autoMemoryEnabled": false` in the file the notice names: your
  `~/.claude/settings.json` (or the one under `CLAUDE_CONFIG_DIR`), or the project's
  `.claude/settings.local.json`. A project's `.claude/settings.json` is shared through the
  repository, so when it turns auto memory on, the notice names that project's
  `.claude/settings.local.json`, which overrides it on your machine only.
- **Managed settings.** The notice says managed settings turn it on. Ask whoever manages
  the machine.
- **A settings `env` block.** Set `CLAUDE_CODE_DISABLE_AUTO_MEMORY` to `"1"` under `env`
  in the file the notice names.
- **The shell.** Set `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` where Claude Code starts.
  Unsetting it is not enough: without it the settings files decide, and auto memory is
  on by default.
- **Codex.** Set `memories = false` under `[features]` in `~/.codex/config.toml` (or under
  `CODEX_HOME`).

The notes stay in their folder after you switch native memory off; nothing deletes them.
The client no longer reads them into its sessions.

## What Loom counts

When a session ends, the plugin's run for it records which store the session saved to:

- **Agent saves to Loom**: the agent's calls of a Loom memory write tool
  (`loom_memory_set`, `loom_memory_update`, `loom_memory_update_by_id`,
  `loom_memory_pin`, `loom_memory_bulk_set`, `loom_decision_record`, or `loom_op` naming
  one of them). A failed call is not counted.
- **Agent saves to Claude Code auto memory or Codex memories**: the agent's file edits in
  the native memory folder. `MEMORY.md`, the folder's index, is not counted.
- **Written by the harness**: native memory files that are new or changed since the
  session started and that no edit of this session's agent names, such as the summaries
  Codex writes for its memories. See [Limits](#limits) for what else this count includes.

The plugin counts from file names, times and sizes on your machine; it reads no note and
sends none. A count shows as "no data" when the plugin cannot know it: all three for a
session that started before the plugin counted, or that went a day without a tool call
(the plugin's state for it is then removed), the native and harness counts where the
plugin cannot locate the native memory folder, the harness count for a folder of more
than 1,000 files, and a Codex session's Loom saves until its hooks see a Loom tool. A
session that went off the record sends no counts.

On the dashboard, a run's replay on the Runs page lists them under **Where this run
saved**, and its **Wrote** column adds the native saves, as in `3 · auto memory 1`. With
a Loom server of this release or later, only you and your namespace's admins see a run's
counts; an older server keeps them as ordinary run metadata, which every member of the
namespace can read. **Health → Namespace** shows the share of agent saves that went to
native memory over the sessions closed in its window. `LOOM_RUN_LEDGER=off` turns the
counts off with the session's run.

## Limits

- Session start and `loom-status` read neither macOS managed preferences nor the Windows
  registry policy (`SOFTWARE\Policies\ClaudeCode`); `loom doctor --client` reads both, so
  on such a machine their rows can differ.
- `CLAUDE_CODE_PROJECT_DIR_NAME` is not a settings key, so `loom doctor --client` sees it
  only when run from the shell that sets it.
- With git older than 2.13, started in a subdirectory of a checkout, the plugin cannot
  tell which checkout is the main one. It looks the folder up from the directory the
  session started in, and may not find it.
- Codex settings written as an inline table, an array or a multi-line value are not read
  at session start or by `loom-status`, which then say nothing about Codex's memories;
  `loom doctor --client` reads them.
- The harness count also includes edits by other sessions to the same folder, and files
  the agent wrote with a shell command. Sessions in linked worktrees of one repository
  share a Claude Code auto memory folder, and Codex keeps one folder for all projects.
  The namespace's total counts such a file once for each session open when it changed.
