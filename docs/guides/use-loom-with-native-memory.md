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
