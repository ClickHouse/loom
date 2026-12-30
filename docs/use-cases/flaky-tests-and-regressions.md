---
title: Is this test flaky or did my change break it?
description: ClickHouse Loom reads a test's CI history and the flaky-test issues that name it, then ranks merged pull requests that may have caused a failure.
---

# Is this test flaky or did my change break it?

ClickHouse Loom reads a test's CI history and the flaky-test issues that name it, then ranks merged pull requests that may have caused a failure. `tracker.test_signal` answers from the history, `tracker.flaky` answers from the issues, and `code.bisect_candidates` ranks the pull requests without proving a cause.

The complaint is that "Claude Code loves breaking stuff and then declaring it an existing error". The job is to "triage test failures" and to say "which PR caused this" only when the history supports a candidate. These operations are experimental ([status](../reference/status.md)).

## What to ask before calling it an existing error

`tracker.test_signal` reads the test's CI runs from the checks table. `verdict` is one of:

| Verdict                | Meaning                                                                                       |
| ---------------------- | --------------------------------------------------------------------------------------------- |
| `flaky`                | The history matches the deployment's flaky thresholds (fail rate, flips, same-commit reruns). |
| `regression_candidate` | The history looks like a break, not a flip.                                                   |
| `infra_candidate`      | Failures line up with a storm across unrelated tests.                                         |
| `no_signal`            | Silence, not health.                                                                          |
| `unknown_test`         | No test carries that name. The answer includes names it matches.                              |
| `tracker_unavailable`  | The history could not be read. Nothing in the answer is a claim.                              |

`tracker.flaky` does not read that history. It matches flaky-test issues whose title holds every token of the test name. `verdict` is `flaky_by_issue`, `no_flaky_signal` or `tracker_unavailable`. `no_flaky_signal` is silence, not "this test is stable". Pass `include_signal: true` to run `tracker.test_signal` in the same call.

Both ops are on the `tracker` toolset and run through `loom_op` from a `coding` session. [CI test history](../features/tracker/overview.md#ci-test-history).

## Set up the history

`tracker.test_signal` has nothing to read until a checks source is set. Resolution order:

1. The tracker source entry's `checks.from` ([source entry options](../features/tracker/record-contract.md#source-entry-options)).
2. The source's own `checks` table.
3. `LOOM_TRACKER_CHECKS_FROM` (empty by default).

`code.bisect_candidates` needs merged pull request history. The `code_pr_history` worker is off by default (`LOOM_CODE_PR_HISTORY_ENABLED`). [PR history](../features/code-index/history-and-prs.md).

## Which pull request might have broken it

`code.bisect_candidates` ranks merged pull requests to investigate. It does not build the repository, run the test, or prove a cause. Pass `bad_sha` when you know a commit at or before the first observed failure. That commit's time is the `before` bound. It is not a reproduction.

Read `candidates_from`, `epistemic` and each candidate's `matched_paths` and `score` beside the list. `epistemic: "lower_bound"` means an empty list excludes nothing. `candidates_from: "code_history"` means the scan used the repository's own pull request history, not a tracker diff. [Bisect candidates](../features/code-index/history-and-prs.md#bisect-candidates-codebisect_candidates).

## What it does not do yet

`no_signal` and `no_flaky_signal` are not a clean bill of health. A candidate ranking is not "which PR caused this". With no checks source, `tracker.test_signal` cannot answer. With pull request history off, the bisect scan does not run over merged pull requests.

## Related

- [Tracker](../features/tracker/overview.md)
- [PR history and regression candidates](../features/code-index/history-and-prs.md)
- [Runs and PR history](runs-and-pr-history.md)
