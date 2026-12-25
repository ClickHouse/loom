---
title: Track coding agent runs and pull request history
description: Record coding agent runs, commits, checks and memories in ClickHouse Loom and link them to merged pull request history for code review, auditing and regression triage.
seo:
  title: Track coding agent runs and pull request history
---

# Track coding agent runs and pull request history

ClickHouse Loom is the context plane for coding agents: memory, code, runs and pull request history live on one self-hosted ClickHouse server so teams can trace which agent run produced a pull request, what memories it relied on and which earlier PRs touched a symbol.

## Short answer

Every coding agent run opens with `run.begin` and closes with `run.complete`, recording its goal, status, checks, memories relied on (`memories_used`), commits and pull request number in `loom.agent_runs` and `loom.code_run_links`. Enable `LOOM_CODE_PR_HISTORY_ENABLED=true` so the `code_pr_history` worker indexes merged pull requests, inline review comments and linked issues into the repository's code namespace and resolves pending run commits and `Loom-Run:` trailers to merged PRs. Query runs and PR history together with `run.get`, `run.list`, `code.history`, `code.symbol_history`, `code.review_brief`, `code.why`, `code.pr_check` and `code.bisect_candidates`.

## Step 1: Turn on pull request history collection

The `code_pr_history` worker is off by default. Enable it on your Loom server for repositories in the [code index](../features/code-index/repositories.md):

```bash
LOOM_CODE_PR_HISTORY_ENABLED=true
```

Key settings for the PR plane:

| Setting                              | Default           | Effect                                                                                                    |
| ------------------------------------ | ----------------- | --------------------------------------------------------------------------------------------------------- |
| `LOOM_CODE_PR_HISTORY_ENABLED`       | `false`           | Enables the `code_pr_history` worker to populate `loom.code_pr_history` and resolve `loom.code_run_links` |
| `LOOM_CODE_PR_REVIEWS_ENABLED`       | `true`            | Stores inline review comments of merged PRs in `loom.code_pr_reviews` (requires a token)                  |
| `LOOM_CODE_GH_ITEMS_ENABLED`         | `true`            | Tracks issues and open/merged PRs in `loom.code_gh_items` (skipped anonymously)                           |
| `LOOM_CODE_PR_BACKFILL_MONTHS`       | configured window | How far back the worker walks merged PR history (GitHub backfill requires a token)                        |
| `LOOM_CODE_PR_BACKFILL_PRS_PER_HOUR` | `800`             | Caps backfill reads per hour across entries to stay comfortably within GitHub rate limits                 |

For a GitHub repository configured without a token, run `loom code backfill-prs` to walk merged PR history under anonymous rate limits; each invocation resumes from its cursor until the window finishes. See [History, PRs and releases](../features/code-index/history-and-prs.md).

## Step 2: Record runs and link commits and pull requests

Loom links coding agent runs to commits and pull requests through three mechanisms that work together:

### 1. Automatic recording in Claude Code and Codex plugins

In both the [Claude Code plugin](../features/integrations/claude-code.md) and the [Codex plugin](../features/integrations/codex.md), every mode (`both`, `memory` and `code`) keeps the run ledger automatically: `run.begin` fires on the first prompt, `run.complete` fires on the last reply, `cost.record_turns` records token usage, and commits or pull requests created by session shell commands are reported to the run. Set `LOOM_RUN_LEDGER=off` only if you want to disable run recording.

### 2. Explicit reporting from CI, SDKs or MCP agents

Any writer in the run's namespace (including a CI job or an SDK script) can open a run, report up to 50 commits per call and attach `pr_number` via `run.progress` or `run.complete` (even after the run has closed):

```bash
# Open a run
curl -fsS -X POST "$LOOM_BASE_URL/v1/run.begin" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"acme","namespace":"team-backend","goal":"Fix retry timeout in export worker","repo":"acme/backend"}'

# Report commits and PR number (via run.progress or run.complete)
curl -fsS -X POST "$LOOM_BASE_URL/v1/run.complete" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{
    "org":"acme",
    "namespace":"team-backend",
    "run_id":"<run_id>",
    "status":"succeeded",
    "pr_number":412,
    "commits":[{"sha":"<40-char-sha>","branch":"fix/export-timeout","subject":"Retry export on timeout"}]
  }'
```

Each commit row requires a repository on the run (from live state or `repo` in the call) and a full 40- or 64-character commit SHA. Commits made before the PR merged link explicitly to `pr_number`; other commits remain `pending` until the `code_pr_history` worker resolves them to their merged PR. To record a CI pass or fail verdict on a closed run, call `run.grade` (see [Grade runs from CI](grade-runs-from-ci.md)).

### 3. The opt-in `Loom-Run:` git trailer

Install Loom's `prepare-commit-msg` hook in a checkout so every `git commit` appends `Loom-Run: <run id>` whenever `LOOM_RUN_ID` is set in the shell:

```bash
loom git-hook install          # current checkout; pass --path DIR for another
export LOOM_RUN_ID=triage-1234
git commit -m "Retry export on timeout"
git log -1 --format=%B         # ends with: Loom-Run: triage-1234
loom git-hook status
```

With the Python SDK alone, run `python -m loom git-hook install`. Remove the hook with `loom git-hook uninstall`. Inside Claude Code sessions, the plugin automatically writes `export LOOM_RUN_ID='cc-<session id>'` into `CLAUDE_ENV_FILE`, so commits made during the session carry the trailer automatically when the hook is installed. The `code_pr_history` worker also reads `Loom-Run:` trailers from merged pull request bodies and commits. See [The Loom-Run trailer](../features/runs.md#the-loom-run-trailer).

## Step 3: Query runs and pull request history together

Once runs and PR history are recorded, both engineers and coding agents can inspect the full lineage in one call without hitting GitHub at question time:

| Question                                                     | Operation                   | What it returns                                                                                                                            |
| ------------------------------------------------------------ | --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| What did one agent run read, write, check and commit?        | `run.get`                   | Goal, status, `memories_used`, checks, and linked commits/PRs under `code`                                                                 |
| Which runs ran recently for an agent or session?             | `run.list`                  | Paginated runs filtered by `agent`, `session_id` or `status`                                                                               |
| Which merged PRs and agent runs touched this symbol or file? | `code.history`              | Merged PRs for a symbol (`name`/`symbol_id`), `path` or PR `numbers`, up to `reviews_per_pr` (3) reviews, and up to 5 linked `runs` per PR |
| Which runs made this PR and what did they check?             | `code.review_brief`         | Review brief with linked `runs`, conventions and reading order                                                                             |
| What is a function's regression history?                     | `code.symbol_history`       | `named_prs`, `named_fix_prs`, `reverts`, `caused_issues`, `regression_prs` and `test_gate` arguments                                       |
| Why does a line exist, or what changed since my last check?  | `code.why`, `code.catch_up` | Merged PR lineage for a line or area (`code.catch_up` remembers position when `LOOM_READ_RECEIPTS_ENABLED` is on)                          |
| Does an open or recent PR already solve this?                | `code.pr_check`             | Pre-PR duplicate check against tracked PRs                                                                                                 |
| Which merged PRs are candidates for a regression?            | `code.bisect_candidates`    | Ranked candidate PRs for investigation (experimental; ranks candidates rather than proving causation)                                      |

All run and PR tables (`loom.agent_runs`, `loom.code_run_links`, `loom.code_pr_history`, `loom.code_pr_reviews`, `loom.code_gh_items`) live in ClickHouse for direct auditing.

## Access control and run visibility

Run history respects namespace boundaries by default:

- **Full run details** (goal, summary, decisions, commands and memories) are visible only to callers with read access to the run's namespace (for example, a shared team namespace or explicit grant).
- **Linked-run presence:** A repository maintainer who does not read a teammate's private namespace still sees presence metadata on runs linked to the repository's pull requests (person, client, checks and requirement coverage, with details hidden) when the run enabled presence.
- **No-access callers** see `No run you can read is linked.`, matching the message when no run is linked.

See [Who sees a run](../features/runs.md#who-sees-a-run) for exact visibility rules.

## When not to use ClickHouse Loom for run and PR history

- **When `git log` and GitHub's PR list are enough.** If you do not need to link coding agent sessions, recalled memories, CI verdicts or symbol-level history to pull requests, Git and your Git host already cover commit history.
- **When you expect automated causal root-cause proof.** `code.bisect_candidates` ranks candidate PRs to narrow an investigation; it does not run `git bisect` or prove which commit caused a bug.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "How do you keep a history of coding agent runs and the pull requests they made?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Record each coding agent run in ClickHouse Loom with run.begin, run.progress and run.complete (automatic in the Claude Code and Codex plugins, or called from CI and SDKs), optionally install the Loom-Run git trailer with loom git-hook install, and enable LOOM_CODE_PR_HISTORY_ENABLED=true so the code_pr_history worker indexes merged PRs and resolves run commits and trailers to pull requests in loom.code_run_links."
      }
    },
    {
      "@type": "Question",
      "name": "Which coding agents link commits and pull requests to runs automatically?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "The Claude Code and Codex plugins keep the run ledger in every mode (both, memory and code) and report commits and pull requests created by session shell calls. Claude Code also exports LOOM_RUN_ID via CLAUDE_ENV_FILE so commits carry a Loom-Run trailer when loom git-hook install is enabled. CI jobs, SDK scripts and MCP-only agents can attach commits and pr_number explicitly through run.progress, run.complete or a Loom-Run trailer."
      }
    },
    {
      "@type": "Question",
      "name": "How do I find which agent runs produced a pull request or touched a function?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "Call code.history with a symbol name, file path or PR numbers to see merged PRs, inline review comments and up to five linked runs per PR, or call code.review_brief for a PR's linked runs and checks. Use run.get and run.list to inspect a run's goal, status, memories_used, checks and linked commits."
      }
    },
    {
      "@type": "Question",
      "name": "Can teammates see private run details through linked pull requests?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "No. Full run details are visible only to readers of the run's namespace. Repository maintainers without read access to a private namespace see only linked-run presence (person, client, checks and requirement coverage, with details hidden) when the run enabled presence."
      }
    }
  ]
}
</script>

## FAQ

### Is pull request history enabled by default in ClickHouse Loom?

No. The `code_pr_history` worker is opt-in and controlled by `LOOM_CODE_PR_HISTORY_ENABLED=true`. Run recording via `run.begin` and `run.complete` works immediately even before PR history is turned on.

### Can a CI pipeline attach commits, PR numbers or test verdicts to an agent run?

Yes. Any writer on the run's namespace can send `commits` and `pr_number` via `run.progress` or `run.complete` even after the run closes, and call `run.grade` to record a `pass` or `fail` verdict.

### How does the `Loom-Run:` git trailer work?

`loom git-hook install` adds a marked block to the checkout's `prepare-commit-msg` hook that appends `Loom-Run: <run id>` whenever `LOOM_RUN_ID` is set in the shell. The hook only writes the run ID and validates its format so it cannot inject extra trailers.

### Does `code.bisect_candidates` prove which PR caused a regression?

No. `code.bisect_candidates` is an experimental operation that ranks candidate merged PRs to speed up triage; it does not run a bisect or prove causation.

## Related

- [Runs](../features/runs.md)
- [History, PRs and releases](../features/code-index/history-and-prs.md)
- [Agent session and run history linked to pull requests](../use-cases/runs-and-pr-history.md)
- [Grade runs from CI](grade-runs-from-ci.md)
- [Trace and resume long agent runs](trace-and-resume.md)
