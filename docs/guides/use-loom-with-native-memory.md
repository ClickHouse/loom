---
title: Use Loom with Claude Code auto memory or Codex memories
description: What the Loom plugin says when Claude Code auto memory or Codex memories keep notes beside Loom, how to keep both, and how to move the notes into Loom and switch native memory off.
---

# Use Loom with Claude Code auto memory or Codex memories

Claude Code's auto memory and Codex's memories keep notes on your machine, in files only
that client reads. Loom holds the facts your teammates and your other tools share. The
Loom plugin reads which native memory is on and how many notes it holds, says so once,
and leaves the choice to you: keep both, or import the notes into Loom and switch native
memory off. The plugin never changes the client's settings or its notes.

## What session start shows

Where the memory plane runs and native memory is on with notes, session start shows you
one notice, for example:

```text
Loom: Claude Code auto memory keeps 12 notes for this project beside Loom. Import them with the loom CLI: loom import-native-memory --client claude-code. Once they are served, switch it off: set "autoMemoryEnabled": false in ~/.claude/settings.json. How-to: https://loom.clickhouse.com/docs/guides/use-loom-with-native-memory
```

The agent gets a line in its needs-attention section, once a week and sooner when the
count rises:

```text
12 Claude Code auto memory notes for this project sit beside Loom; if asked where memories go, explain, but never change that setting or run the import.
```

The notice shows once for each memory folder, and again when native memory is newly
turned on. A note written while settings say native memory is off shows it once more,
worded "was written … although settings say off". Codex counts the rollout summaries of
its memories, which cover all projects.

`/clickhouse-loom:loom-status` (Codex: `$loom-status`) and `loom doctor --client` show
the same state on a `native memory` row: on or off, what decided it, the folder and the
count.

## Keep both

To keep native memory beside Loom and stop the line and the notice, set any one of:

- the Claude Code plugin option `native_memory` to `both`
  (`claude plugin install clickhouse-loom@loom --config native_memory=both`);
- `LOOM_NATIVE_MEMORY=both` in the environment the client starts in;
- `"native_memory": "both"` in `~/.loom/config.json`, which Codex reads too.

They stay quiet until native memory is newly turned on, or a note is written while
settings say it is off. `loom-status` adds `native_memory=both keeps session start quiet
about it` to its row.

## Install the loom CLI

The import runs on the machine that holds the notes, from the `loom` command of the
server package. The plugin does not ship it. With Python 3.12 or later:

```console
$ uv tool install clickhouse-loom-server
```

or `pipx install clickhouse-loom-server`, from a release that has
`import-native-memory`. From a clone of the repository, `pip install -e .` installs the
same command. Loom Lite's `clickhouse-loom-lite` puts no `loom` on `PATH`. The command
reads the server URL and token as the plugin does
([client commands](../reference/cli.md)).

## Import the notes

```console
$ loom import-native-memory --client claude-code
```

Run it from the project, with `--client codex` for Codex's memories. Without `--apply` it
lists what it would write and writes nothing; `--apply` writes the notes into your Loom
namespace.

## Check the notes are served

A namespace whose review rule holds new writes as proposals keeps the imported notes out
of recall until an admin accepts them. Search for one of them, or look on the dashboard's
Memories page, before you switch native memory off.

## Switch native memory off

The notice names the place that turned native memory on:

- **A settings file.** Set `"autoMemoryEnabled": false` in the file the notice names: your
  `~/.claude/settings.json` (or the one under `CLAUDE_CONFIG_DIR`), or the project's
  `.claude/settings.json` or `.claude/settings.local.json`.
- **Managed settings.** The notice says managed settings turn it on. Ask whoever manages
  the machine.
- **A settings `env` block.** Set `CLAUDE_CODE_DISABLE_AUTO_MEMORY` to `"1"` under `env`
  in the file the notice names.
- **The shell.** Set `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` where Claude Code starts.
  Unsetting it is not enough when a settings file turns auto memory on.
- **Codex.** Set `memories = false` under `[features]` in `~/.codex/config.toml` (or under
  `CODEX_HOME`).

The notes stay in their folder after you switch native memory off; nothing deletes them.

## Limits

- Session start does not read macOS managed preferences. `loom doctor --client` does.
- `CLAUDE_CODE_PROJECT_DIR_NAME` is not a settings key, so `loom doctor --client` sees it
  only when run from the shell that sets it.
- With git older than 2.13, started in a subdirectory of a checkout, the plugin cannot
  tell which checkout is the main one. It looks the folder up from the directory the
  session started in, and may not find it.
- Codex settings written as an inline table, an array or a multi-line value are not read
  at session start, which then says nothing about Codex's memories.
