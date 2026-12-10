# copy-rule-preview-and-run

A typed call to `memory.copy_rule.run`: preview what a copy rule would propose, then run
the revision the preview answered. It creates nothing and deletes nothing: the rule is one
a person saved in the namespace
([copy rules](https://loom.clickhouse.com/docs/features/namespaces-and-sharing/#copy-rules)).

With `@clickhouse/loom` installed:

```bash
LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme \
  npx tsx index.ts team-support runbooks            # preview
LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme \
  npx tsx index.ts team-support runbooks --apply    # preview, then run that revision
```

## What it shows

1. `MemoryCopyRuleRunInput` and `MemoryCopyRuleRunOutput`, imported as types: the request
   is built once and the answer is read through its declared fields.
2. A preview: `client.memory.copyRuleRun(request)` with `dry_run` left out writes no
   memory and answers the rule's `revision`, the counts and one row a memory.
3. Counts that can be `null`: an answer with `source_counts: "withheld"` holds no count
   over the source, so the script prints "source counts withheld" and reads none of them
   as a number.
4. A run: with `--apply`, and only when the preview would propose something, the same
   request is sent with `dry_run: false` and `revision: preview.revision`. The rule's
   owner makes this call; each new match becomes a proposal another administrator decides.
5. A refusal: a `LoomError` carries the server's code, status and message.

`npm run check` type-checks `index.ts` against the SDK's source. No live output is
attached to this example.
