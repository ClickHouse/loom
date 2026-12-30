---
title: "How do I give a code review agent our past review comments and conventions?"
description: "Turn on merged pull request history so a review agent can read past comments, a reading order, and the checks maintainers repeat."
seo:
  title: "How do I give a code review agent our past review comments and conventions?"
---

# How do I give a code review agent our past review comments and conventions?

## Short answer

"How to build an AI code reviewer with memory" starts with the repository's own review history, not a model trained on it. ClickHouse Loom stores merged pull requests, their inline review comments, and the checks maintainers repeat, and a review agent reads them with `code.review_brief` and `code.conventions`. "Learns from review comments" here means those comments are rows the next review can read. It does not mean the server fine-tunes a model.

## Turn on pull request history

The `code_pr_history` worker is off by default (`LOOM_CODE_PR_HISTORY_ENABLED`). With it off, and with no `loom code backfill-prs`, the history tables are empty and the history operations have nothing to rank. [History, PRs and releases](../features/code-index/history-and-prs.md).

Inline review comments of merged pull requests land in `loom.code_pr_reviews`. The same worker writes them when `LOOM_CODE_PR_REVIEWS_ENABLED` is on, which it is by default, and a token is set: `LOOM_CODE_GITHUB_TOKEN` or the repository entry's `github_token`. Anonymous access does not fill review comments.

Review comments, the issue mirror (`loom.code_gh_items`) and open pull request heads are read from GitHub. A Forgejo host fills `loom.code_pr_history` and not those three. An entry with `forge: git` reads merged pull requests from its git mirror. Labels, reviewers and the open time stay empty, and the row links to no pull request page. [Forgejo hosts](../features/code-index/history-and-prs.md#forgejo-hosts).

History stops at the indexed head. A change merged after the newest commit the index contains is left out.

## The review brief and a reading order

`code.review_brief` reads the brief built when the pull request merged: the class of each changed file, the touched functions with their callers and fan-in, the tests that cover them, and what reviewers said.

`order: "reading"` (the default order is `stored`) also serves those functions in the order a reviewer reads them: entry points first, then what they call, then cycles, then test files. The steps are computed on the read. They are not stored with the brief. A server that does not order the brief names `order` in `ignored_args`. [Reading order](../features/code-index/history-and-prs.md#reading-order).

`open: true` reads an open pull request from the mirror, against the indexed head. An open pull request is not indexed code. Its call edges are the indexed head's: a call the pull request adds is not an edge yet. [History stays inside the indexed head](../features/code-index/history-and-prs.md#history-stays-inside-the-indexed-head).

The two fields are independent. A call can send either, or both.

At the `standard` and `full` tiers the brief's rationale section reads decisions and constraints whose `files` or code links touch the pull request's files, through `memory.for_file`, from the repository's trunk code namespace. That section is decisions and constraints, not every lesson on the file. Lessons on a definition come back from `code.symbol` and the other code reads, each with whether that code moved, changed, or is gone. [Code index operations](../features/code-index/operations.md).

## What reviewers usually check

`code.conventions` states the repository's recurring maintainer checks as facts over one pull request's diff (`pr_number`, `head_sha`, `files` or `diff`). `rules` narrows which checks run. The diff it reads is capped at `LOOM_CODE_CONVENTIONS_DIFF_MAX_BYTES`. It does not state an opinion. [Review briefs and conventions](../features/code-index/history-and-prs.md#review-briefs-and-conventions).

A reading-order brief attaches up to three of those evidence rows on the steps, when the pull request's files and diff are available. Without them, no step has conventions, and `reading_causes` names `conventions_unknown:<n>`.

## What the comments do not prove

`code.bisect_candidates` ranks merged pull requests to investigate for a reported bug. A candidate's score is an investigation ranking, not a probability of causation. The operation does not build the repository, run tests, or prove that a candidate caused the bug. [Bisect candidates](../features/code-index/history-and-prs.md#bisect-candidates-codebisect_candidates).

The brief's history section can name earlier fixes, reverts and culprit pull requests of a touched function (`regression_prs`). Read that list as where to look. `code.blame_range` is exact for which pull request last touched a line, and not for which change introduced a bug. Its note says so.

`code.pr_check` sees an open pull request's title and files, not its body or its symbols. Its duplicate verdict is a heuristic.

## When another tool fits better

A bot whose job is to post a review on the pull request is a different program. ClickHouse Loom stores the history and answers `code.review_brief` and `code.conventions`. It does not open the review or submit the comment.

A repository that is not on GitHub does not get inline review comments, the issue mirror or open pull request heads from this worker. Merged pull request history can still be filled from Forgejo, or from the git mirror when the entry sets `forge: git`. A checkout's `git log`, read on the machine that has the clone, is the history when you have not turned the worker on and you do not need it joined to the code index.
