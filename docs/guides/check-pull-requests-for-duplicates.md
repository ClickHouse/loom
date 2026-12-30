---
title: Check an AI pull request or issue against what is already filed
description: ClickHouse Loom returns duplicate_of, related or none for a draft, and lists issues and pull requests that already say it.
---

# Check an AI pull request or issue against what is already filed

ClickHouse Loom returns `duplicate_of`, `related` or `none` for a draft, and lists the issues and pull requests that already say the same thing. `tracker.duplicate_check` is the verdict, `tracker.similar` is the list, and `tracker.links` names a pull request that probably fixed an issue as a computed candidate.

"AI slop PRs are becoming a real pain to deal with" when a new report repeats one that is already filed. These operations are experimental ([status](../reference/status.md)). On public ClickHouse issues, `tracker.duplicate_check` ranked the older issue first for 91 of 104 recorded duplicates and called 2 of 100 issues with no recorded link a duplicate. That result is one tracker's, and those issues are easier than many trackers'. [Duplicate check](../benchmarks/results.md#duplicate-check-on-public-clickhouse-issues).

## Set up the record

Two ways to give the ops something to read:

- A [GitHub source](../architecture/document-sources.md#a-github-source) syncs issues and pull requests into ClickHouse Loom. A tracker binding with `store: loom` then answers from those documents, with no external database and no [tracker feed](../architecture/github-feed.md). [Tracker binding over Loom's store](../features/tracker/loom-store.md).
- The tracker feed fills a team database, and a read-only tracker source serves it. Use that when the record must live in the team's database, or when the deployment does not sync the code host into ClickHouse Loom.

Link the tracker to the repository with `code.repo.set_source` (`tracker_namespaces`) so a code namespace reads it. [Linking a tracker to a repository](../features/tracker/overview.md#linking-a-tracker-to-a-repository).

## Run the check before the report is filed

Call `tracker.duplicate_check` with the draft `title` and `body`. From a contributor's agent, that call is `loom_op` on the `coding` toolset, or the listed tool on the `tracker` toolset. A CI job uses the same HTTP op (`POST /v1/tracker.duplicate_check`) with a viewer token. ClickHouse Loom does not ship a workflow that opens or closes pull requests for you.

`tracker.similar` takes the same report as `text` and lists issues and pull requests. Its `epistemic` is `lower_bound`: a miss does not prove that no similar report exists.

`tracker.links` takes an `issue_number` or a `pr_number`. `verdict: "none"` means the computed list held no row above the floor. It does not mean no fix exists. `verdict: "not_computed"` means the daily pass has not covered that number. `epistemic` is always `candidate`.

## Read the verdict

| Field                       | What to do with it                                                                                            |
| --------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `verdict: "duplicate_of"`   | The draft matches an existing item. `items` names it.                                                         |
| `verdict: "related"`        | Close, not the same report. Read `items` and `related_prs`.                                                   |
| `verdict: "none"`           | No item at the duplicate line. `none` carries no `items`. File it only after you read `epistemic`.            |
| `epistemic: "degraded"`     | A leg did not answer. A `none` is not clearance.                                                              |
| `epistemic: "uncalibrated"` | No stored fit. The verdict is `related` at most, and `confidence` is null.                                    |
| `undecided: true`           | The top candidate sits between related and duplicate and shares the component. A person should read the list. |
| `tracker_unavailable: true` | Nothing was read. The verdict is not a claim.                                                                 |

`answer` is one sentence: already reported, fixed by which pull request, or a pull request that may already address it. [Duplicate check](../reference/operations/tracker.md#trackerduplicate_check).

## What it does not do yet

A `none` verdict does not clear a draft. The link pass does not write a `fixes` edge. The ranking does not replace a maintainer reading the report. The measured duplicate rate above is one public tracker, not a rate for every repository.

## Related

- [Tracker](../features/tracker/overview.md)
- [Runs and PR history](../use-cases/runs-and-pr-history.md)
- [Tracker feed](../architecture/github-feed.md)
