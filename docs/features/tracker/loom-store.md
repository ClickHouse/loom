# Tracker binding over Loom's store

A tracker binding with `store: loom` reads no external database. It serves the
[record contract](record-contract.md) from the documents, facets and strong links that
Loom already holds in a set of namespaces, such as the issues and pull requests a
[GitHub source](../../architecture/document-sources.md#a-github-source) syncs. `tracker.item`, `tracker.links`,
`tracker.release` and `tracker.answer` answer from it with no external registration, no
credential and no feed job.

## What it reads

- **Items.** The documents of the binding's read namespaces whose address matches a
  family's template: issues at `github://{container}/issues/{number}` and change requests
  at `github://{container}/pull/{number}` by default. Only the containers a tracker
  namespace lists in `repos` are read, as for any tracker namespace. The `github` kind
  lower-cases a repository in its addresses, so a binding of that kind stores its `repos`
  and its audience containers lower-cased, and reads a repository a caller names in
  another spelling as that one.
- **Item columns.** `id`, `source_id`, `number`, `url`, `title`, `body`, `author`,
  `is_private`, `created_at` and `updated_at` come from the document itself. Every other
  column comes from the facet field `columns` maps it to, or reads as its contract default.
  The title drops the `#<number> ` prefix a code-host document carries.
- **Edges.** The strong links between two items the caller reads, of the relations
  `relations` maps to edge types, each end followed through a `moved` alias. A lead link,
  a removed link and a link whose validity ended are not edges, nor is a link of an
  extractor version that the
  [links audit](../../architecture/links.md#extractor-audits) serves as a lead, nor a row
  stored under the name of a derived rule that a read namespace registers, since a rule's
  links are computed at read. The reads that follow one item's links, such as
  `tracker.item`'s record, take no link of an item stored in a derived shadow, because
  Loom's link reads admit no shadow row. A list read that joins the whole `edges` table
  takes such a link when the caller's label scope reads the shadow.
- **Derived tables.** A table of `tables` is built from one family's items: one row per
  item, or one per value of its `explode` facet. Its columns read facets (`facet:<field>`),
  item columns (`item:<column>`, `item:container`) or the exploded value (`explode`),
  each optionally followed by `|upper` or `|lower`.

A logical table the binding does not project reads as an empty table, and the templates
that need it answer `not_provided`, naming it.

## The spec

Only `store_spec.read_namespaces` is required:

```bash
loom call tracker.source.add org=acme name=code store=loom \
  namespaces:='[{"namespace":"qa-team","repos":["acme/widgets"]}]' \
  store_spec:='{"read_namespaces":["team"]}' dry_run:=true
```

The answer carries the spec the binding stores, with every default written out:

```json
{
  "read_namespaces": ["team"],
  "kinds": {
    "issue": { "kind": "github", "address": "github://{container}/issues/{number}" },
    "change": { "kind": "github", "address": "github://{container}/pull/{number}" }
  },
  "columns": { "state": "state", "merged_at": "merged_at", "base_branch": "base_ref" },
  "relations": {
    "fixes": "fixes",
    "references": "references",
    "duplicate_of": "duplicate_of",
    "caused_by": "caused_by",
    "backport_of": "backport_of",
    "reverts": "reverts"
  },
  "tables": {}
}
```

- `kinds` defaults to the `github` kind's issues and change requests. A template names
  `{container}` and `{number}` once each and ends with `{number}`.
- `columns` defaults to the facets the `github` kind writes on a change request when every
  family is of that kind, and to none otherwise. An explicit `{}` is kept.
- `relations` defaults to the contract's relations under their own names. Each relation
  must be registered in one of the read namespaces and hold one edge type.
- `tables` has no default: the `github` kind writes no release facets, so `release_items`
  reads as empty until a spec derives it, for example:

  ```json
  {
    "release_items": {
      "family": "issue",
      "explode": "release",
      "columns": {
        "release_version": "explode",
        "issue_number": "item:number",
        "issue_repo": "item:container",
        "status": "facet:release_status",
        "issue_state": "facet:state|upper",
        "fix_version": "facet:fix_version",
        "updated_at": "item:updated_at"
      }
    }
  }
  ```

`tracker.source.add` refuses a spec with more read namespaces than
`knowledge_search_max_namespaces`, a mirror or derived namespace, a kind that is no source
kind or keeps no numbered items (only `github` item addresses end in a number), an address
outside its kind's, a relation no read namespace registers, and a relation a read namespace
registers as a derived rule, each with `BAD_STORE_SPEC`.
A namespace the caller does not administer answers 403 `AUTH_INSUFFICIENT`, in the words a
namespace that does not exist gets. A spec of the wrong shape, such as a template that does
not end with `{number}`, a namespace named twice, an unknown column or table, or two edge
types of one relation, answers `VALIDATION_FAILED`. The add waits until every replica runs
a build that reads such bindings, and answers 503 `rollout_incomplete` until then
([upgrades](../../operations/upgrades.md#tracker-bindings-on-looms-store)).

## Item ids

An item's id is `item_id(<family>, <host document id>)`: the host's stable id of the
document (`source_document_id` in its metadata), which a move or a change of visibility
keeps. A document without one takes its address instead, so its id changes when it
moves. An edge's ends carry the same ids as the items.

## Who reads what

A binding reads only its own org's namespaces, and each read only what its caller may
read:

- the read namespaces the caller may view, under a narrowed token's audience;
- the derived shadows of those namespaces whose label sets the caller holds;
- no document with an access list, no superseded version, and no body of a document with
  hidden text;
- no document every other read of its namespace leaves out: a copy of a source whose
  connection went unverified past the bound
  ([unverified copies](../../architecture/document-sources.md#copies-of-a-connection-nobody-verified)),
  or a document of a source set to withhold whose deletion clock is past its bound
  ([a source past its deletion bound](../../architecture/document-sources.md#a-source-past-its-deletion-bound));
- no edge whose other end the caller cannot read; such an edge is dropped and never
  counted.

A read namespace whose grant could not be verified refuses the read, and so does a
directory or label state that cannot be read. A withhold state that cannot be read does
not refuse: the read leaves out what it could not judge, such as every copy in a namespace
whose copy stamps were not read or every document with a `source:` tag in one whose
withhold cards were not, and its `degraded` notes say `knowledge: copy_stamps_unread` or
`knowledge: source_withhold_unread`. A namespace the directory classifies restricted gives
private rows, which a standard tracker namespace does not serve.
Background workers never read a binding on Loom's store: it has no caller. So the link
candidates and the embedding workers skip it, and the nightly backport report and the
weekly risk fit leave out a code namespace bound to it.

A run's record of its reads counts a reply as served from every read namespace and
readable shadow the caller's scope reads, with every label a row of it may carry, so a
write the run makes afterwards is labelled from them.

## What it does not serve

- **Computed link candidates.** `tracker.links` answers its candidates `not_computed`;
  its record's `fixes` come from the binding's strong links.
- **Text searches.** No worker embeds a binding on Loom's store, and a search of item text
  would scan every item's body. `tracker.similar` answers no items on it, each leg
  `not_computed`, and reads nothing. A duplicate check's lexical and frames legs and its
  error names find nothing on it, a bisect reads no vocabulary and no cause statements
  from it, and a review brief and a symbol history list no open issue that names a
  function.
- **Credential and mapping operations.** `tracker.source.rotate`, `tracker.source.inspect`
  and `tracker.source.set_mapping` refuse a binding on Loom's store with `NOT_EXTERNAL`.
  `tracker.source.set_mapping` refuses `store` and `store_spec` on any binding with
  `store_switch_unsupported`: a binding keeps the store it was added with.

## Checking a binding

`tracker.source.check` and `loom tracker-contract-check` report a binding on Loom's store
from its stored spec, with no credential: what it provides, the columns it holds and each
template's readiness. `tracker.source.check` checks the audience of each restricted
namespace against the same report, and `tracker.source.set_audience` the audience it sets.
A namespace that declares no audience is named as serving nothing, and the containers an
audience declares are not sampled. `tracker.source.list` shows its row with `store: loom`
and `mode: loom`, a closed breaker, no freshness counts and no feed, and its `store_spec` to
an admin of every one of its namespaces.

## Cache and erasure

A read's rows stay in the process cache for at most `tracker_loom_store_cache_ttl_s`
seconds (30 by default, at most 300; 0 caches nothing), keyed by the caller's read scope.
A deleted or erased document leaves tracker answers within that bound. No other cache
keeps what a read of the binding answers, as it follows each caller's reach: a review
brief that read it is served and not stored, a pull request's context pack leaves its
tracker section out without reading it, and a duplicate check that read it is not
replayed. A review brief's tracker, history and blame sections all read the binding, so a
code namespace bound to it has no stored brief: the ingest builds none, and each
`code.review_brief` call runs the full build, whose time the answer's `build_ms` reports.
The binding keeps no copy of the documents, facets or links it reads; its registry row
holds namespace names, kinds, facet fields and relation names, and no content.

## Load

A read by item ref or by one column's values reads about one granule of each table per
item it names, whatever the store's size. A read by ref binds the items' addresses
against the documents' primary key and reads their facets from the facet rows keyed by
item, in one read for every facet column. A read by value first finds the items holding
the value by the facets' `(field, value)` key, then reads those items the same way. A list
read with neither, such as counts by severity, reads every item of the namespace's
containers, and each facet field it reads whole. `bench/tracker_store_load.py` loads a
store of a given size on a dedicated ClickHouse and measures each tracker op's latency
against its budget; it makes no provider call.

## Related

- [Record contract](record-contract.md): tables, columns, mapping mode, sources
- [Tracker overview](overview.md): what the ops answer
- [Configuration reference](../../reference/configuration.md#tracker)
