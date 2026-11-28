---
name: loom-setup
description: >
  Use when the user asks to set Loom up in this repository, or to add, update
  or remove Loom's instruction block, or after a `Loom:` line or the status
  check says the repository's instruction file has no Loom block. Writes the
  short block that makes the agent call Loom's tools into CLAUDE.md
  (AGENTS.md under Codex). NOT for a Loom that is quiet for another reason
  (loom-status).
disable-model-invocation: true
---

# loom-setup — make this repository's agent call Loom

An agent follows its project's instruction file and rarely calls a tool on
the strength of a tool listing. Setup writes one short block, between two
markers, naming the Loom call to make first for the install's mode (`code`,
`memory` or `both`). It changes nothing outside the markers, creates the
file when there is none and calls no server.

Run it from the repository; add `--remove` when the user asked to take the
block out:

```bash
LR="${CLAUDE_PLUGIN_ROOT:-$(ls -d ~/.codex/plugins/cache/loom/loom/*/ 2>/dev/null | sort -V | tail -1)}"; sh "${LR%/}/bin/loom-node" "${LR%/}/bin/loom-setup.mjs"
```

It prints one line: the file, and whether the block was written, updated,
already current or removed. Then tell the user:

- which file changed, and that committing it is their call: teammates get
  the block only from a committed file. Do not commit it unasked.
- the block applies from the next session; this one read the file at its
  start.

A block written for another mode or by an older plugin is replaced in place
by the same command. The file is CLAUDE.md, or AGENTS.md under Codex and
where CLAUDE.md imports it with a line `@AGENTS.md`.
