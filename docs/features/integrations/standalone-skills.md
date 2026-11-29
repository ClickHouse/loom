# Skills without the plugin

Loom's memory, code and status skills are published as standalone bundles for a client
that reaches Loom only through its MCP server or HTTP API: a chat client that takes
uploaded skills, or a coding agent with a personal skills directory and no Loom plugin.
This page says which route fits which client, how to install a bundle, what it cannot do,
and how a copy that has fallen behind the server is noticed and replaced.

## Which route

| You use Loom from                                                        | Route                                                                                                   | What you get                                                                                                                           | How it updates                              |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------- |
| Claude Code or Codex                                                     | the plugin: [Claude Code](claude-code.md), [Codex](codex.md)                                            | the skills, and hooks that capture the session and put memories in front of the model at session start, on a prompt and before an edit | the client's plugin manager                 |
| Any client connected to the MCP server, an SDK or HTTP                   | the server's guide: the experimental [`mentor.guide`](../../reference/operations/mentor.md#mentorguide) | the `loom` guide as text in a reply, always the server's own version; nothing is installed and nothing loads it for the model          | with the server                             |
| An agent that installs skills from a repository                          | the `loom` and `loom-code` skills: [coding agents](index.md#coding-agents)                              | the guide and the code-index skill as files the agent loads by their descriptions                                                      | install again                               |
| A chat client that takes uploaded skills, or a personal skills directory | a standalone bundle (this page)                                                                         | `loom-memory`, `loom-code` and `loom-status`, written from the plugin's skills for a client with no hooks                              | by hand, [below](#a-copy-that-falls-behind) |

Use one route per client. The plugin, the repository's skills and the bundles each carry
a skill named `loom-code`, and a client with two of them lists both.

## The bundles

Each release attaches these files. Their names carry no version, so the links download
the latest release's:

| File                                                                                             | Holds                                                                                                         |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------- |
| [`loom-skills.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip) | all three skill directories, to unpack into a personal skills directory                                       |
| [`loom-memory.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-memory.zip) | `loom-memory`: what to save, the shape of a write, how to read Loom's answer, the review at the end of a task |
| [`loom-code.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-code.zip)     | `loom-code`: which code-index tool answers which question, and when to work locally instead                   |
| [`loom-status.zip`](https://github.com/ClickHouse/loom/releases/latest/download/loom-status.zip) | `loom-status`: why Loom is quiet (connection, token, grant, version), checked through ops alone               |

A bundle is a directory in the Agent Skills format: `SKILL.md` with `name`,
`description`, `license` and `metadata.version` in its frontmatter and nothing else, a
`reference.md` beside it where the skill has one, and the license. Every description is
under 200 characters, because a client sends it with every request and a chat client's
upload refuses a longer one. The skills name ops and MCP tools only; they run no script.

A bundle needs Loom connected in the same client: [MCP clients](mcp-clients.md) for an
agent, [hosted builders and chat apps](mcp-clients.md#hosted-builders-and-chat-apps) for a
chat client's custom connector.

## Install in a personal skills directory

A coding agent reads personal skills from a directory in your home directory, one
directory per skill, named after the skill:

```bash
curl -fLO https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip
unzip -o loom-skills.zip -d ~/.claude/skills   # Claude Code
unzip -o loom-skills.zip -d ~/.agents/skills   # Codex
```

Start a new session and ask which skills are available: `loom-memory`, `loom-code` and
`loom-status` are listed. To share them with a repository's other users instead, unpack
into the repository's skills directory (`.claude/skills/` or `.agents/skills/`) and commit
it. Where the client reads a rule file, add the
[agent instructions](agent-instructions.md) block too: it tells the model to load Loom's
context at the start of a task, which no skill does.

## Upload to a chat client

A chat client that accepts custom skills takes one zip per skill, with the skill's
directory at the root of the zip. `loom-memory.zip`, `loom-code.zip` and `loom-status.zip`
have that layout: upload each one where the client manages its skills, and switch it on.
Leave `loom-code.zip` out when no repository is indexed.

A skill uploaded to one client is not reliably available in another, and an upload never
reaches a personal skills directory: install in each client you use.

## What a standalone skill cannot do

The plugin's hooks do these, and a skill is text the model reads:

- **No session capture.** Nothing records the session's tool calls, its summary or its
  conversation turns. A fact the model does not write with `memory.set` is not kept.
- **No prompt-time pointers.** Nothing puts memories, a file's team rules or code-index
  evidence in front of the model at session start, on a prompt or before an edit. The
  model has to call `loom_context_pack` or `loom_search` itself.
- **No gates.** Nothing redirects a whole-file read to the code index, runs
  `namespace.validate` when the model stops, or names the tests of a change.
- **No client checks.** `loom-status` reads what the server answers; it cannot inspect the
  client's configuration.

[What the hooks do](claude-code.md#what-the-hooks-do) lists each one.

## A copy that falls behind

A bundle is a copy: when an op or a field changes in a later release, the copy keeps the
old text. Three things make that visible.

- **The copy states its version.** `metadata.version` in the frontmatter, and the line
  `Loom version of this copy: X.Y.Z` under the title, name the Loom version the bundle was
  generated from.
- **The model compares it with the server's.** Each skill tells the model to read the
  server's `version`, from the `mentor.guide` reply or `GET /v1/health`, when a call the
  skill names is refused as unknown or answers `ignored_args`, or when you ask whether the
  skill is current. When the server's is newer, the model says the copy is older than the
  server and follows the server's guide and `loom_op {"op": "help"}` where they differ.
- **`loom-status` compares on every run.** Its version step is part of the diagnosis.

A change that no refusal signals, such as better guidance for the same op, is noticed only
when you ask or run `loom-status`. So replace the copies when the server is upgraded:

```bash
grep -m1 "Loom version of this copy" ~/.claude/skills/loom-memory/SKILL.md
curl -fLO https://github.com/ClickHouse/loom/releases/latest/download/loom-skills.zip
unzip -o loom-skills.zip -d ~/.claude/skills
```

In a chat client, delete the uploaded skill and upload the new zip. A pinned version is at
`https://github.com/ClickHouse/loom/releases/download/vX.Y.Z/loom-skills.zip`.

## How the bundles are made

`scripts/codegen/standalone_skills.py` writes `integrations/standalone-skills/skills/`
from the plugin's skills, and `make lint` fails when a bundle differs from what it would
write, so a change to one of those skills changes its bundle in the same pull request.
The text that differs outside the plugin is one table in
`scripts/codegen/portable_skills.py`; the generator refuses output that still names a
hook, a slash command, a script or a skill the bundle does not carry
([code generation](../../development/code-generation.md#standalone_skills)).

## Related

- [Agent instructions](agent-instructions.md): the rule-file block for a client without the plugin.
- [MCP clients](mcp-clients.md): connecting a client to the server.
- [Release process](../../development/release-process.md#installing-from-a-github-release): the files a release attaches.
