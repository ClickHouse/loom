# Check direct calls before measuring retrieval

Score the same files after a clean build and after refreshing an earlier build to the same revision. This local command reads three JSON Lines files and prints JSON. It needs no server or model.

```sh
PYTHONPATH=$PWD .venv/bin/python bench/code_site_quality.py labels.jsonl clean.jsonl incremental.jsonl
```

## Prepare complete files

Review every invocation in each chosen file independently of the two outputs. Keep files with no calls, deleted files, repeated calls on one line and unsupported files in the selection. Include callbacks used as values, shadowed names, alternate overloads and global initializers as negative controls. Freeze this list before capturing outputs.

Each file has a key. Use the same authorized repository view and the same source bytes across captures. Record the final revision and blob from each checkout independently. Use a fixed marker for an absent blob. The build identifies the target and derivation inputs, including the producer version, options and exclusions. Use separate reports for different producers. The reader checks that the keys agree. The collector must verify their provenance and that a refresh actually ran.

A label row lists the source language and every expected call. An empty list marks a reviewed negative. Only predictions on these files count toward negative violations. Predictions on any file can reduce precision. Add `"deleted":true` for a deletion.

```json
{
  "key": {
    "scope": "view",
    "repo": "lib",
    "revision": "r",
    "build": "opt",
    "path": "src/run.cc",
    "blob": "b"
  },
  "language": "cpp",
  "expected": [
    {
      "from_qualified_name": "run",
      "to_qualified_name": "use",
      "to_signature": "(int)",
      "line": 4,
      "site_ranges": [
        [80, 90],
        [95, 100]
      ]
    }
  ]
}
```

A capture row contains the file from a normalized compiler delta or an equivalent export. Materialize the full refreshed state, including unchanged files and the effects of tombstones. An incremental patch alone cannot establish parity. Include `edges` even when empty. Preserve signatures, confidence and held calls.

```json
{
  "key": {
    "scope": "view",
    "repo": "lib",
    "revision": "r",
    "build": "opt",
    "path": "src/run.cc",
    "blob": "b"
  },
  "status": "present",
  "file": {
    "path": "src/run.cc",
    "edges": [
      {
        "from_qualified_name": "run",
        "to_qualified_name": "use",
        "to_signature": "(int)",
        "line": 4,
        "site_ranges": [
          [80, 90],
          [95, 100]
        ]
      }
    ]
  }
}
```

For a deletion use status `deleted` with an empty file record that has `deleted` set to true. Use `skipped` or `unsupported` with `file` set to null when the producer cannot supply a current file. A missing row, duplicate file or identity mismatch stops the comparison.

## Read the report

- The unit is one directed invocation with its caller, callee, both signatures, one-based line and half-open byte range in the original source. Grouping and order do not affect parity. Duplicate output uses up precision. An unlocated call counts as one unverified prediction.
- Mark both labels and actual calls with the evidence level under review. Confidence defaults to 1 for exact calls. Any lower confidence goes into a separate candidate score. Held calls count toward parity only. Other edge kinds and symbol tables are outside this check.
- `changed` counts files where the two observed states or their multiset of calls differ, including confidence at stored precision. `unknown` counts files missing either observation. Check `state_errors` as well. Two builds can agree on the wrong file state. A gap loses expected recall. Inspect `differences` for affected identities.
- Check per-language and per-repository recall, precision and negative violations alongside the totals. An undefined fraction is null. Repository groups use both scope and repository name. Macro means report the number of defined groups. The site-level Wilson intervals are descriptive. Sites in a repository can be correlated. Keep independent holdout repositories and compare paired results before changing a serving policy.

## Verify a frozen selection across languages

The three-file comparison can describe a subset even when a language or a difficult file disappeared from all three inputs. Use `code_site_holdout.py` to check a set of independently reviewed direct-call controls.

1. Before collecting outputs, select the files and fix the minimum coverage for each language. Freeze the reviewed labels as JSON Lines in the format above and record the SHA-256 of those bytes in a separate plan.
2. Record the plan's SHA-256 with the independent reviewer. Collect the two runs separately and keep the SHA-256 of each export with the collector. Use these recorded values when checking the files. Recomputing all three from the files under review would defeat the check.
3. Keep the evidence for each review and each build. Use repository names that identify the same repository across authorized views. Exclude tuning repositories from the holdout. A digest can check agreement with the recorded bytes. The reviewer and collector establish the origin of those bytes, the independence of the labels and the fact that the refresh ran.

```sh
PYTHONPATH=$PWD .venv/bin/python bench/code_site_holdout.py plan.json labels.jsonl clean.jsonl incremental.jsonl \
    --plan-sha256 "$PLAN_SHA256" --clean-sha256 "$CLEAN_SHA256" --incremental-sha256 "$INCREMENTAL_SHA256"
```

### Prepare the plan

Write one JSON object. All digests use 64 lowercase hexadecimal characters.

| Field                 | Value                                                                                                                                                                                   |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `producer`, `version` | Name and version of the producer under test                                                                                                                                             |
| `labels_sha256`       | Digest of the complete label file, including line endings                                                                                                                               |
| `languages`           | Object keyed by at least two distinct language names. Each value fixes positive integers for `positive_files`, `negative_files` and `repositories`. Set `repositories` to at least two. |
| `files`               | Array of selected files. Each has the same `key` and `language` as its label, plus the fields below.                                                                                    |

For each file record the source as `source` (`repository`, `synthetic` or `production_shaped`), the label method as `oracle` (`review` or `compiler`) and the digest of the independent review or compiler evidence as `evidence_sha256`. Set `base_revision` to the earlier revision the refresh starts from. Record the digest of the build inputs as `inputs_sha256`. Include build options, exclusions, compiler coverage and artifact identities in those inputs.

### Record the observations

Each exported row starts with the capture fields above. Include the observed `producer`, `version`, `inputs_sha256` and the digest of the run record in `receipt_sha256`. A clean row has `"mode":"clean"` and `"base_revision":null`. A refreshed row has `"mode":"incremental"` and the actual earlier `base_revision`. Keep the run records separate from each other and from the labels' evidence.

### Interpret the check

A missing or extra file, an altered digest or a provenance mismatch stops the check. For valid inputs the report retains the ordinary scores and gives the observed support and gaps for every planned language. The command exits with status 1 if any language fails.

- A positive file has an exact expected invocation. A negative file is live with no expected calls. A deletion or a candidate-only label supplies neither. A repeated path in the same repository counts once across builds, revisions and views. A positive path cannot serve as its own negative.
- A repository counts only when files marked `repository` supply both controls in that language. Synthetic and production-shaped cases also count toward the file minima.
- Missing or additional direct calls, candidates on negative controls, a wrong or unknown file state or any difference in the normalized observations prevents verification.

`verified` covers these pinned direct-call controls only. It cannot establish population precision, the quality of inferred links or a release decision. Inspect the sample sizes, intervals and repository-level results separately.
