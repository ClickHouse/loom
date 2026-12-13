"""The request fields a client checks the server applied.

A server a release behind serves a call whose field it does not know: it answers 200
without it and names a top-level field in `ignored_args`, and drops a field of each bulk
entry without naming it. This table names, per op, the fields a client checks and, per
field, the answer field only a server that applied it sends with a value ('':
`ignored_args` alone tells). The Python and TypeScript SDKs raise `NotAppliedError`
(`OlderReplicaError` for `expected_revision`) when an answer shows a sent field was not
applied; the SDK generators copy the table into `loom.ops.APPLIED_FIELDS` and each
TypeScript `OpSpec.appliedFields`. A field of each item of a list is written
`entries[].<name>` and must name a proof."""

APPLIED_FIELDS: dict[str, dict[str, str]] = {
    # A guarded write answers `outcome`; a guarded bulk add answers `outcomes`.
    "knowledge.add": {"expected_revision": "outcome"},
    "knowledge.bulk_add": {"entries[].expected_revision": "outcomes"},
    "knowledge.delete": {"expected_revision": "outcome"},
    # Reads, whose fields `ignored_args` alone tells: a missing document answers
    # `line_count` null whether or not `lines` was applied.
    "knowledge.get": {"lines": ""},
    "knowledge.list": {"delimiter": "", "property_equals": ""},
    "knowledge.update_metadata": {"expected_revision": "outcome"},
    "knowledge.upsert": {"expected_revision": "outcome"},
}
