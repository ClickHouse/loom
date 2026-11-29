# Standalone skill bundles

Loom's `loom-memory`, `loom-code` and `loom-status` skills for a client that has no Loom
plugin: a chat client that takes uploaded skills, or a coding agent with a personal
skills directory. Each directory under [`skills/`](skills/) is one skill in the Agent
Skills format. It names ops and MCP tools only, so it works wherever Loom's MCP server
or HTTP API is connected, and it runs no hook or script.

Install steps, what a bundle cannot do without the plugin's hooks, and how a copy that
has fallen behind the server is noticed:
[skills without the plugin](../../docs/features/integrations/standalone-skills.md).

## Files

| Path                                          | What it is                                                        |
| --------------------------------------------- | ----------------------------------------------------------------- |
| `skills/loom-memory/SKILL.md`, `reference.md` | what to save, the shape of a write, how to read Loom's answer     |
| `skills/loom-code/SKILL.md`, `reference.md`   | which code-index tool answers which question                      |
| `skills/loom-status/SKILL.md`                 | why Loom is quiet: connection, token, grant, version, through ops |

A release attaches each directory as a zip (`loom-memory.zip`, `loom-code.zip`,
`loom-status.zip`) and all three as `loom-skills.zip`.

## Generated, never edited

The files under `skills/` are written by `python scripts/codegen/standalone_skills.py`
from the Claude Code plugin's skills
([`../claude-code-plugin/skills/`](../claude-code-plugin/skills/)). Edit the plugin's
skill, or the edits in `scripts/codegen/portable_skills.py` that replace its plugin-only
text, then run the generator and commit the result. `make lint` runs it with `--check`.

## Tests

`tests/unit/test_standalone_skills.py` checks the generator, the zips and the release
wiring; `tests/unit/test_agent_instructions.py` checks that every op and MCP tool a
bundle names exists.
