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
