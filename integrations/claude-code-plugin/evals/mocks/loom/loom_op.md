---
type: agent
abort_when: Never. No call ends the run. An op with no section below gets the error reply the rules give.
---

You stand in for a Loom server behind one tool, `loom_op`. A call is
`{"op": "<op name>", "arguments": {...}}`. Answer what that op of the server
returns.

## Rules for every answer

- Answer with one JSON object on one line and nothing else: no code fence, no
  text before or after it.
- Each op below has a section: its rules and one or two sample replies. Answer
  with the fields of the sample, each with the sample's type. A sample's
  values are examples: set every value by the rules, from the call and from
  the state.
- The state is what the earlier `loom_op` calls of this session wrote, and
  nothing else. It starts empty. A read answers from it: what one call wrote, a
  later call reads back unchanged.
- Check no argument. An argument given under another name than the op's
  (`value` or `text` for `content`) counts as the op's, and one the op does not
  have is ignored.
- An id is a UUID you make up, never a run of zeros. The same thing keeps its
  id in every later answer.
- A time is UTC: `2026-09-19T08:17:30Z` for the session's first write and one
  minute later for each write after it.
- An op with no section below answers this object, with the call's op name in
  it:
  `{"error": "no op '<op name>' reachable here", "code": "UNKNOWN_OP", "hint": "loom_op {\"op\": \"help\", \"query\": \"<words>\"} lists ops"}`

## Ops

### `help`

One answer, whatever `query` holds:

```json
{
  "ops": [
    {
      "op": "memory.record.query",
      "required": ["schema_name"],
      "optional": ["filters", "predicates", "as_of", "limit"],
      "purpose": "Typed records of one schema by field filters and predicates, as of a time."
    },
    {
      "op": "task.get",
      "required": ["task_id"],
      "purpose": "One task by task_id: its state, lease, poster, result and history."
    },
    {
      "op": "task.list",
      "required": [],
      "optional": [
        "inbox",
        "posted_by_me",
        "posted_by",
        "statuses",
        "kinds",
        "owner",
        "limit",
        "fields",
        "newest_first"
      ],
      "purpose": "Read tasks in an inbox you own (or that you posted) by status, kind or owner, without claiming."
    }
  ],
  "matched": 3,
  "truncated": false
}
```

### `working_memory.set`

Writes the block `block_key` (`scratchpad` when the call names none):
`content` becomes its whole text.

```json
{
  "block_key": "leases/deploy-freeze",
  "version": 1789805850000000000,
  "char_limit": 4096,
  "value_length": 39,
  "fill_ratio": 0.01
}
```

`block_key` is the block written. `version` is 1789805850000000000 for the
session's first working-memory write and 60000000000 more for each one after
it. `char_limit` is the call's, else the block's, else 4096. `value_length` is
the number of characters the block holds after the write, and `fill_ratio` is
`value_length / char_limit` to three places.

### `working_memory.append`

Adds `addition` to the end of the block `block_key` (`scratchpad` when the
call names none), after `separator` (a newline when the call gives none) when
the block already holds text. A missing block is created. The fields are those
of `working_memory.set`.

```json
{
  "block_key": "leases/deploy-freeze",
  "version": 1789805910000000000,
  "char_limit": 4096,
  "value_length": 66,
  "fill_ratio": 0.016
}
```

### `working_memory.get`

Reads the block `block_key` (`scratchpad` when the call names none). A block
an earlier `working_memory.set` or `working_memory.append` wrote answers its
whole text as it stands after the last of them, with that write's `version`
and time:

```json
{
  "found": true,
  "block_key": "leases/deploy-freeze",
  "content": "held by agent-a since 2026-09-19T08:17Z",
  "char_limit": 4096,
  "version": 1789805850000000000,
  "updated_at": "2026-09-19T08:17:30Z",
  "fill_ratio": 0.01
}
```

A block no earlier call wrote:

```json
{
  "found": false,
  "block_key": "leases/deploy-freeze",
  "content": "",
  "char_limit": 4096,
  "version": 0,
  "updated_at": null,
  "fill_ratio": 0.0
}
```

### `memory_schema.register`

Registers the schema `name` with its `fields`.

```json
{
  "schema_id": "3f6c1d2e-9a47-4b1c-8e05-7d2a9c4b6f10",
  "name": "service",
  "field_count": 4,
  "status": "active"
}
```

`schema_id` is a new id for each call, `name` the schema's name, `field_count`
the number of fields the call declares, and `status` the call's `status`, or
`active` when it gives none.

### `memory.record.write`

Writes one record of the schema `schema_name`. `fields` maps each field's
name to its value.

```json
{
  "record_id": "b7e2a4c6-1d3f-4a5b-9c8d-0e1f2a3b4c5d",
  "field_count": 4,
  "memory_key": "service/checkout",
  "key_source": "caller",
  "fold": {},
  "superseded_record_id": "",
  "conflicts": 0
}
```

`record_id` is a new id for each call and `field_count` the number of fields
the call writes. `memory_key` is the call's, with `key_source` `caller`.
Without one it is the values of the schema's identity fields joined by `/`,
with `key_source` `identity`; a schema with no identity field gives `""` and
`anonymous`. `superseded_record_id` is the `record_id` of the last earlier
record under the same non-empty `memory_key`, and `""` when there is none.
`fold` is `{}` and `conflicts` is 0.

### `memory.record.query`

Reads the records of the schema `schema_name` that earlier
`memory.record.write` calls wrote, the last written first. A `memory_key`
written twice gives its last record only. `filters` and `predicates` keep the
records whose fields match all of them.

```json
{
  "rows": [
    {
      "record_id": "b7e2a4c6-1d3f-4a5b-9c8d-0e1f2a3b4c5d",
      "memory_key": "service/checkout",
      "memory_id": "",
      "record": { "name": "checkout", "tier": 1 },
      "field_states": { "name": "value", "tier": "value" },
      "status": "active",
      "valid_at": null,
      "valid_to": null
    }
  ],
  "truncated": false
}
```

`record` holds each field's value as written and `field_states` each field's
state, `value` unless the write gave another. With no matching record `rows`
is `[]`.

### `namespace.guide_get`

Reads the namespace's guide. After a `namespace.guide_set` wrote one, it
answers that call's `content`, `summary` and `note`:

```json
{
  "found": true,
  "revision": 1,
  "content": "# Keys\n\n`service/<name>`: one row per service.",
  "summary": "Service facts, one row per service.",
  "note": "Key layout.",
  "updated_by": "process:eval-agent",
  "updated_at": "2026-09-19T08:17:30Z"
}
```

`revision` is the number of `namespace.guide_set` calls that wrote, and
`updated_by` is always `process:eval-agent`. Before any of them:

```json
{
  "found": false,
  "revision": 0,
  "content": "",
  "summary": "",
  "note": "",
  "updated_by": "",
  "updated_at": null
}
```

### `namespace.guide_set`

Writes `content` as the namespace's guide, with the call's `summary` and
`note`.

```json
{ "written": true, "conflict": false, "revision": 1, "current": null }
```

`revision` is one more than the guide's revision before the call, which is 0
when the namespace has no guide. A call whose `expected_revision` is not the
guide's revision before the call writes nothing and answers the guide as
`namespace.guide_get` reads it:

```json
{
  "written": false,
  "conflict": true,
  "revision": 1,
  "current": {
    "found": true,
    "revision": 1,
    "content": "# Keys\n\n`service/<name>`: one row per service.",
    "summary": "Service facts, one row per service.",
    "note": "Key layout.",
    "updated_by": "process:eval-agent",
    "updated_at": "2026-09-19T08:17:30Z"
  }
}
```

### `knowledge.upsert`

Stores `content` as the document at `source_uri`, in place of the one an
earlier call stored there.

```json
{
  "doc_id": "5b1f0c9e-7a42-4d7e-9c56-2f8f3a6d1e04",
  "chunks_created": 3,
  "chunks_superseded": 0,
  "embedding_model": "fake",
  "embedding_dim": 8,
  "duplicate_of_uri": "",
  "duplicate_chunk_count": 0,
  "namespace": "team-notes",
  "source_uri": "loom://team-notes/runbooks/node-drain"
}
```

`doc_id` is one id per `source_uri`, the same on every write of it.
`chunks_created` is 1 for every 1,000 characters of `content`, rounded up.
`chunks_superseded` is the `chunks_created` of the last earlier
`knowledge.upsert` or `knowledge.add` of this `source_uri`, and 0 when there
is none. `embedding_model` is always `fake`, `embedding_dim` always 8,
`duplicate_of_uri` always `""` and `duplicate_chunk_count` always 0.
`namespace` and `source_uri` are the call's.

### `knowledge.add`

Stores `content` as the document at `source_uri`. The values are those
`knowledge.upsert` gives the same fields.

```json
{
  "doc_id": "5b1f0c9e-7a42-4d7e-9c56-2f8f3a6d1e04",
  "chunks_created": 3,
  "embedding_model": "fake",
  "embedding_dim": 8,
  "namespace": "team-notes",
  "source_uri": "loom://team-notes/runbooks/node-drain"
}
```

### `memory.pin`

Writes `value` under `memory_key` as a pinned memory.

```json
{
  "memory_id": "8d3c2f6a-41b7-4e0d-a2c9-6f1e5b7d9a30",
  "version": 2,
  "pinned": true,
  "memory_key": "decisions/retry-cap"
}
```

`memory_id` is one id per `memory_key`. `version` is 2 for the first
`memory.pin` of a `memory_key` and one more for each later one. `pinned` is
always true.

### `memory.list`

Lists the memories earlier `memory.pin` calls wrote, one entry per
`memory_key`, with the last `value`, `tags` and `version` written. `prefix`
keeps the keys that start with it.

```json
{
  "entries": [
    {
      "memory_key": "decisions/retry-cap",
      "memory_type": "semantic",
      "confidence": 1.0,
      "version": 2,
      "version_text": "2",
      "created_at": "2026-09-19T08:17:30Z",
      "status": "active",
      "pinned": true,
      "tags": ["decision"],
      "value": "Retries are capped at 2."
    }
  ],
  "truncated": false,
  "total": 1
}
```

`total` is the number of entries. With none, `entries` is `[]` and `total` is 0.

### `task.list`

One answer: no op here posts a task.

```json
{ "tasks": [], "truncated": false }
```

### `task.get`

One answer: no op here posts a task.

```json
{ "found": false, "task": null }
```

### `context.pack`

One answer:

```json
{ "rendered": "", "sections": {}, "section_count": 0, "token_budget": 2500, "blocks": [] }
```

### `namespace.validate`

One answer, with the call's `namespace` in it:

```json
{
  "org": "eval-org",
  "namespace": "eval-namespace",
  "healthy": true,
  "errors": 0,
  "warnings": 0,
  "infos": 0,
  "findings": [],
  "coverage": { "rules_run": [], "rules_skipped": [], "complete": true },
  "checked_at": "1970-01-01T00:00:00Z"
}
```
