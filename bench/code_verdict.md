# Compare cost, elapsed time and answer quality

Run `bench/code_verdict.py` offline after a [paired study](code_launch.md).
It checks a candidate F against local tools A, a read-only comparison server E
and the shipped plugin D. The decision applies to this study only. It cannot
establish production readiness or the performance of a client outside the study.

## Before the run

Save the launcher plan as `frozen.json`. Set the held-out repositories, sample
size, client, model, repeats, budgets, matched checkout and grader before testing.
Choose the repository count from pilot variance. Repetitions do not add
independent repositories. Each task needs arms A, D, E and F and a Boolean
`known_site`. B and C can help explain a change but do not enter this decision.

Record the following design in `design.json`. Replace the placeholder digest
with the output of the command below. Give every task its own list of required
claims. Choose criteria such as the responsible definition, path, direction of
a call or a justified statement that evidence is missing. Archive the design,
ground truth and plan independently before seeing any results. The reader
compares the plan with the digest. It cannot attest when a file was created.

```json
{
  "plan_digest": "replace",
  "min_repositories": 12,
  "rubric": {
    "cart": ["owner", "caller", "affected_test"]
  }
}
```

```bash
PYTHONPATH=$PWD .venv/bin/python -c 'import json; from bench.sdk_issue_resolution import digest; print(digest(json.load(open("frozen.json"))))'
```

## Grade and reconcile

Mask treatment, cost and timing from the graders. Shuffle the answers. Have a
separate operator map the blind IDs back to attempts after grading. Each line
of `cards.jsonl` records the adjudicated result for one attempt. Score omissions
as false. Count unsupported definite claims separately. Supply a scorecard
for every A, D, E and F attempt, including unsuccessful attempts. The operator
attests to blinding. The reader cannot verify the process.

```json
{
  "attempt": "replace",
  "blinded": true,
  "claims": { "owner": true, "caller": false, "affected_test": true },
  "unsupported": 1
}
```

Supply the [invoice ledger](code_launch.md) with complete client, child and
server model charges. Report hosting, indexing and query compute separately
with `bench/code_billing.py --allocation`. That report gives fully loaded costs
at different levels of reuse.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_verdict.py run design.json ledger.jsonl cards.jsonl
```

## Read the result

All changes are F relative to the named arm. Values are fractions. Claim and
solve rates use absolute differences. Claim accuracy gives each attempt equal
weight across its required claims. Each paired task and repetition has equal
weight. The reader resamples whole repositories 10,000 times with a fixed seed,
keeping repetitions and all arms together. It recomputes ratios of totals for
each draw. The two-sided percentile intervals use a Bonferroni adjustment for
19 estimates at a family error target of 5%. This adjustment does not compensate
for small samples or tuning on the test repositories.

- **Cost** must fall at least 10% per solved task against A and E, with both
  upper bounds below zero. The upper bound against D must be nonpositive.
  All graded attempts contribute to cost, including failures and unused tools.
- **Time** uses elapsed seconds through grading. The median on solved attempts
  must fall at least 10% against A and E, with upper bounds below zero. The
  upper bounds on change in p95 across all attempts and time per solve must
  be at most 5% and 0% respectively. Time per solve includes failed attempts.
- **Individual answers** must retain every correct claim and every solved task
  for the same task and repetition against A, D and E. An increase in the
  number of unsupported claims on any pair also fails this check.
- **Average answers** require a gain of at least three percentage points in blinded
  claim accuracy with a positive lower bound, a nonpositive upper bound on
  the change in unsupported claims per attempt and a solve-rate lower bound
  above minus one percentage point against A and E. A higher repair rate has
  its own test, a positive lower bound on the solve-rate difference.
- **Ordinary work** requires a nonpositive median paired cost change and an
  upper bound below 3% on the change in mean spend against A. Both known-site
  and remaining tasks must pass separately.

Missing assignments and changed controls are errors. Missing charges, grades,
index verification or treatment evidence block the decision. A stream without
tool listings cannot establish treatment. Missing scorecards block answer
claims. Too few repositories or an undefined statistic in more than 1% of
draws leaves that estimate inconclusive. The output retains the paired reports
and reasons. A true `criteria_met` applies only to the measured outcomes.
Repeat on a second client and model family before generalizing.

## Check which answer lost a claim

After the treatment and receipt checks pass, `paired_quality` reports each
comparison with F. Check `missing_scorecards` for attempt IDs and `losses`
for pairs that lost a solve or a required claim, or added unsupported claims.
Either list prevents `criteria_met` from passing. The estimates and their
intervals remain separate. A positive `better_answers` describes the average
and can coincide with a loss on an individual task.

Each loss names the control and candidate attempts. `lost_claims` uses
one-based positions in the task's frozen rubric. For the rubric above, if
F gains the caller but loses the owner, the claim count stays the same and
`lost_claims` is `[1]`. `extra_unsupported` counts the increase on this pair.
Equal counts can hide a change in which unsupported statement appeared.
When a scorecard is missing, the receipts still establish a lost solve.
In that case the report omits both claim fields.

This check identifies losses in the observed attempts. Random variation
between repeated answers can cause a loss. Inspect the paired answers before
attributing the difference to a retrieval change.

## Candidate search evidence

When the frozen F profile selects graph ranking, append
`--searches searches.jsonl` to the command. Use an independent observer of
the compact hook's search requests and replies. Join sessions by the
assignment's isolated grant and attempt ID. Exclude agent-initiated searches.
Record the requested method and the
`connectivity_*`, `focus_paths` and `focus_swaps` integers from
`retrieval_work`. Omit source text, paths, queries and credentials.

The [search event reader](code_service.md) joins an independent request
register to exported ledger events and can write this file.

Write one line per F attempt. Replace the example ID with the assignment ID.

```json
{
  "attempt": "example",
  "complete": true,
  "searches": [
    {
      "connectivity": "support",
      "work": { "connectivity_support": 1, "connectivity_candidates": 2 }
    }
  ]
}
```

Use `off` for an absent method. Keep search requests with missing counters
as empty work objects. A complete observation with no search has an empty
list. Mark any gap in collection with `complete: false`. A client event stream
that omits requests cannot certify that a search never happened.

Missing or incomplete observations block the decision. A graph method needs
at least one complete run with candidates. The one-prompt launcher cannot
observe a prior turn. Focus counters would indicate a different treatment.
Check the frequency of sampled, partial, inactive and unused cases before
interpreting an effect. The paired totals include every attempt. This checks
exposure to a policy. A causal claim about a single feature needs its own
controlled comparison.
