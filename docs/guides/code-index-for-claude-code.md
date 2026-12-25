---
title: Give Claude Code a code index of a large repository
description: Connect Claude Code to ClickHouse Loom's code index so whole-file reads and symbol greps resolve from the index instead of scanning a large repository repeatedly.
seo:
  title: Give Claude Code a code index of a large repository
---

# Give Claude Code a code index of a large repository

ClickHouse Loom is the context plane for coding agents: memory, code and documents share one self-hosted server so Claude Code can look up symbols, callers and file outlines without grepping a large repository on every turn.

## Short answer

Index your repository in ClickHouse Loom and install the `clickhouse-loom` Claude Code plugin. Inside an indexed checkout, the plugin's code shunt (`loom-code-shunt.mjs`) intercepts whole-file `Read` calls on unchanged files longer than `LOOM_SHUNT_MAX_LINES` (default 800 lines) and single-file symbol `Grep` calls, returning the file's declarations or the symbol's definition directly from the index. For MCP-only sessions without hooks, add retrieval guidance to `CLAUDE.md`. For `claude --bare` sessions where hooks do not run, put Loom's `grep`/`rg` shim on `PATH` to annotate matches with their enclosing function via `code.enclosing`.

## Step 1: Index your repository in ClickHouse Loom

A fresh Loom install indexes no repositories. Add a repository through one of two paths:

- **Self-service (dashboard or API):** Open **Repositories → Add repository** in the dashboard, or call `code.repo.add` with `owner/name`, an HTTPS URL or an SSH Git URL. This requires `LOOM_CODE_SELF_SERVICE_ENABLED` (on by default), the `code_ingest` worker, and the repository-job sandbox (or `LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED=true` paired with `LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY=true` for fast-tier indexing by platform admins).
- **Operator-configured:** Add the repository to `LOOM_CODE_REPOS_JSON` (or the scalar `LOOM_CODE_*` settings) and run `loom code backfill`.

Each code namespace indexes one branch (`code-<name>` for the default branch, `code-<name>-<branch-slug>` for additional branches). The worker indexes `LOOM_CODE_BOOTSTRAP_FILES_PER_PASS` (400) files per pass and moves from `embedding` to `ready` once `LOOM_CODE_READY_EMBED_COVERAGE` (0.95) of chunks have embeddings; before that, `code.search` answers lexically. See [Adding repositories](../features/code-index/repositories.md).

## Step 2: Install the Claude Code plugin

Install the `clickhouse-loom` plugin from the ClickHouse Loom marketplace and point it at your Loom server:

```bash
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom \
  --config "server_url=https://loom.example.com/mcp?toolset=coding&schema_profile=plugin" \
  --config token=<writer JWT>
```

### Choose a plugin mode

With `schema_profile=plugin`, the `mode` query parameter controls which planes are active:

| Mode             | Hooks                                                                                 | MCP tools exposed                                          |
| ---------------- | ------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| `both` (default) | Session capture, memory recall, code shunt, code pointers, blast radius and test gate | 21 tools (memory, search and code index)                   |
| `code`           | Code shunt, code pointers, blast radius and test gate only; no session capture        | 14 tools (code tools alone)                                |
| `memory`         | Session capture and memory recall only; no code index requests                        | 7 tools (memory and search tools without code index tools) |

If you only want a code index for Claude Code with zero memory capture or extraction, pass `mode=code`:

```bash
claude plugin install clickhouse-loom@loom \
  --config "server_url=https://loom.example.com/mcp?toolset=coding&schema_profile=plugin&mode=code" \
  --config token=<writer JWT>
```

Update the plugin with `claude plugin update clickhouse-loom@loom`. See [Claude Code plugin](../features/integrations/claude-code.md#modes) for all options.

## How the code shunt stops blind grepping and bulk reads

Inside an indexed checkout, the `PreToolUse` hook `loom-code-shunt.mjs` inspects `Read`, `Grep`, and shell commands running `cat`, `bat`, `less`, `more`, `nl`, `tac`, `head`, `tail`, `sed`, `grep`, `rg` or `gh`.

| Tool call                                                             | When the shunt answers from the index                                                                                   |
| --------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `Read` of a whole file (or `cat`, `bat`, `less`, `more`, `nl`, `tac`) | The file is indexed, unchanged since the indexed commit, longer than `LOOM_SHUNT_MAX_LINES` (800), and outlined in full |
| `Read` with `offset`/`limit` or a `sed -n`/`head`/`tail`/`awk` slice  | The requested span exceeds `LOOM_SHUNT_READ_CAP` (default `0`, off), up to twice per file per session                   |
| Single-file `Grep` for one symbol name                                | Once per symbol per session when the index holds exactly one definition in a file unchanged since the indexed commit    |
| `gh issue list --search` or `gh search issues`                        | Once per query in `both` mode, answered via `tracker.duplicate_check`                                                   |

When the shunt denies a bulk read or symbol grep, it returns the outline (functions, methods, classes and structs with line numbers and headers) or symbol definition directly in the response. Repeating the identical call within ten minutes runs locally (`repeat_allowed`).

### Fail-open guarantees and local edits

- **Edited and untracked files always run locally.** The shunt checks `git status` and compares the working tree against the indexed commit via `code.changed_paths`. Modified, untracked and `changed_since_index` files are never answered with stale line numbers.
- **Targeted calls pass through.** Directory-wide greps, short file reads, multi-part shell commands (`;`, `&&`, `||`, pipes) and unindexed repositories run locally without interference.
- **Strict latency bound.** Any index lookup that does not finish in full within 2.5 s passes through (the hook finishes within 4 s and Claude Code caps it at 5 s).
- **Escape hatches.** Set `local_first=true` (or `LOOM_CODE_LOCAL_FIRST=on`) to stand the shunt down completely, or set `LOOM_SHUNT_GREP=off` or `LOOM_SHUNT_BASH=off` to exempt a specific tool.

Before edits, `loom-file-context.mjs` also surfaces file rules, active teammate runs (`run.intent`) and covering documentation sections; after edits, hooks surface blast radius and linked tests.

## Code index MCP tools available to Claude Code

Claude Code can call the index directly through MCP tools whenever it needs semantic search, exact definitions, structure or call graphs:

- `loom_code_search`: find code by behavior or concept
- `loom_code_symbol`: jump to a symbol definition or `path:line`
- `loom_code_outline`: list declarations and line ranges in a file
- `loom_code_grep`: search exact text across the indexed tree
- `loom_code_callers`: find callers of a symbol
- `loom_code_rename_plan`: build a rename plan guarded against locally changed files

Target a specific branch with `<repository or namespace>@<branch>` (for example `ClickHouse/ClickHouse@26.4`), or query up to 16 repositories together with `repo_group`. See [Code index operations](../features/code-index/operations.md).

## MCP-only sessions and `claude --bare`

- **MCP without the plugin:** An MCP entry exposes tools but does not force Claude Code to call them. Add a short retrieval block to your repository's `CLAUDE.md` telling the agent to use `loom_code_search`, `loom_code_symbol`, `loom_code_outline`, `loom_code_grep` and `loom_code_callers` for indexed paths and fall back to local tools for edited or unindexed files. See [Project instructions for MCP-only sessions](../features/integrations/claude-code.md#project-instructions-for-mcp-only-sessions).
- **`claude --bare` (hooks disabled):** Put Loom's `grep`/`rg` shim on `PATH` (`integrations/grep-shim/bin`) with `LOOM_BASE_URL`, `LOOM_API_KEY` and `LOOM_CODE_NAMESPACE`. The shim preserves every byte and exit code of real `grep` or `rg`, appends each hit's enclosing function via `code.enclosing` within `LOOM_GREP_SHIM_TIMEOUT_MS` (2500 ms), and optionally appends callers, callees and tests when `LOOM_GREP_SHIM_GRAPH=on`. See [The grep shim](../features/integrations/grep-shim.md).

## Verify and measure code-index usage

1. Run `claude plugin list` and confirm `clickhouse-loom@loom` is enabled.
2. Inside an indexed repository, run `/clickhouse-loom:loom-status` to verify the server connection, token, namespace and index health.
3. Inspect what the index answered versus what ran locally in the dashboard under **Repositories → Agent use**, or from a terminal with:

```bash
loom agent-use --client claude-code
```

See [Agent use and session timelines](../features/code-index/agent-use.md).

## When not to use ClickHouse Loom for Claude Code search

- **Small repositories where local `rg` already returns in milliseconds** and a single developer does not need shared memory, cross-repo call graphs or pre-edit context.
- **Workspaces that cannot be indexed on a Loom server** (for example, scratch directories with no Git remote).

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do I give Claude Code a code index of a large repository so it stops grepping everything?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Index your repository in ClickHouse Loom (via Repositories -> Add repository, code.repo.add, or LOOM_CODE_REPOS_JSON with loom code backfill) and install the clickhouse-loom Claude Code plugin. The plugin's code shunt intercepts whole-file reads over 800 lines and single-file symbol greps on unchanged indexed files, returning declarations or definitions directly from the index, while exposing loom_code_search, loom_code_symbol, loom_code_outline, loom_code_grep and loom_code_callers over MCP."
      }
    },
    {
      "@type": "Question",
      "name": "Can I use ClickHouse Loom's code index in Claude Code without turning on memory capture?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Yes. Install the clickhouse-loom plugin with mode=code in server_url (for example /mcp?toolset=coding&schema_profile=plugin&mode=code). Code mode exposes the 14 code tools and runs the code shunt, code pointers, blast radius and test gate while capturing no session turns, observations or memories."
      }
    },
    {
      "@type": "Question",
      "name": "What happens if I edited a file locally since the repository was last indexed?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "The code shunt checks git status and code.changed_paths on every judged call. Any modified, untracked or changed_since_index file runs locally without being intercepted, so Claude Code never receives stale line numbers from an older commit."
      }
    },
    {
      "@type": "Question",
      "name": "Does the code index work with claude --bare when hooks are disabled?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Hooks do not run under claude --bare, but you can place Loom's grep/rg shim (integrations/grep-shim/bin) on PATH. It wraps real grep and rg, preserves stdout and exit codes, annotates matches with their enclosing function via code.enclosing, and optionally adds a dependency-graph block when LOOM_GREP_SHIM_GRAPH=on."
      }
    }
  ]
}
</script>

## FAQ

### How does ClickHouse Loom stop Claude Code from reading huge files in full?

The `clickhouse-loom` plugin installs a `PreToolUse` hook (`loom-code-shunt.mjs`) that checks whole-file `Read` calls and shell file readers (`cat`, `bat`, `less`, `more`, `nl`, `tac`). When an unchanged indexed file is longer than `LOOM_SHUNT_MAX_LINES` (default 800), the hook returns the file's outline with declarations and line numbers from the index instead of dumping the whole file into context.

### Can I use only the code index without session memory?

Yes. Add `&mode=code` to the plugin's `server_url`. Code mode exposes the 14 code tools and keeps the code shunt, code pointers, blast radius and test gate active without capturing chat turns or extracting memories.

### What if Claude Code actually needs the raw file or grep output?

Repeating the identical call within ten minutes runs locally (`repeat_allowed`). Locally edited or untracked files always bypass the shunt automatically, and you can disable the shunt entirely with `local_first=true` (`LOOM_CODE_LOCAL_FIRST=on`).

### How do I see whether Claude Code is using the code index?

Open **Repositories → Agent use** in the Loom dashboard or run `loom agent-use --client claude-code` to see counts of index-answered calls versus local calls per repository.

## Related

- [Claude Code plugin](../features/integrations/claude-code.md)
- [ClickHouse Loom vs code index and code graph tools](best-code-index-for-coding-agents.md)
- [Make the agent use the code index in Cursor, Copilot CLI, Gemini CLI and OpenCode](code-hook-in-other-clients.md)
- [The grep shim](../features/integrations/grep-shim.md)
- [Index an org's repositories for its members](code-index-for-an-org.md)
