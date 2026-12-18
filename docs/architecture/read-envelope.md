# Read envelope

Every read answer that says what it covered, where it was cut or how to read the rest uses
one set of models, defined once in `server/core/read_envelope.py`. This page explains the
rules those models hold, why the module does no I/O, and how a continuation and the
digest of who asks are built. The fields themselves are listed in the
[read envelope reference](../reference/read-envelope.md).

## One model for every coverage block

`Coverage` serves both kinds of read. An answer about another time sets its past-time
fields through `server.core.past_time.build_coverage`, and a read of the present sets its
legs, sources and counts. One wrap serializer (`Coverage._one_shape`) picks the shape from
`clock`:

- With `clock` set, the block dumps the past-time keys in their fixed order, nulls kept,
  and adds a present-time field only when it is set. A client that compares dumps of a
  past-time answer sees the same keys whatever else the model defines.
- Without `clock`, the block dumps `complete`, `legs`, `sources`, `withheld`, `trimmed`
  and `summary`, adds the other present-time fields when set, and never a past-time key.

The JSON schema is generated in validation mode, so the generated SDK types carry every
field, with the past-time ones optional.

`complete`, the summary sentence and the summary view are computed in one place,
`finish_coverage`, from the legs, sources and counts. A read adds what it learned through
`coverage_add_leg`, `coverage_withhold` and `coverage_trim`, then finishes the block once.
The summary sentence reads codes through two word maps, `LEG_WORDS` and `REASON_WORDS`, so
a person reads words while an agent reads the codes in `legs`. A new leg reason needs its
words in the same change; `tests/unit/test_read_envelope.py` fails otherwise.

## Coverage counts only what the caller may read

Coverage is computed after the per-row access check, from what the caller may read:

- A namespace the caller cannot read is never named. A fan-out or scope limit names only
  the readable namespaces it left out, and `namespaces_unread_count` counts the rest
  without naming them.
- An item whose access list excludes the caller is counted nowhere: not in `withheld`,
  not in `trimmed`, not in a leg's `hits`. A count of content the caller cannot see would
  tell them it exists.
- The summary sentence is built from those counts and from readable names, so it can
  reveal no more than the structured block.

## Why the module is pure

`server/core/read_envelope.py` imports only `server.core` and the settings, and does no
I/O. Every plane's api models import the coverage model, and every plane's app code builds
it, so the module sits below all of them (`tests/unit/test_package_contracts.py`). It
imports the past-time value types from `server.core.past_time`; `build_coverage` imports
the model inside the function, which keeps the import one-way at module load. A rule such
as whether a leg was narrowed away is a pure function of the block, which keeps it a table
test with no fake.

## Continuations

`NextCall` is a call: an op and its arguments. A transport renders it for the connection
that asked (`server/transport/next_render.py`, `render_next`), resolving the MCP tool from
the operation registry rather than trusting a stored tool name. An op the connection
cannot reach, hidden from MCP or a write on a read-only connection, renders as nothing,
so the reply never names a call that would be refused.

## Who asks

`principal_set_digest` hashes the canonical JSON of a caller's org, subject, acting
party, audience and `(namespace, role)` reach pairs, sorted and deduplicated, to 32 hex
characters. `server.auth.context.principal_of` is its one caller-side builder. It reads
the token alone (subject, org, a delegated token's creator, the bearer acting for another
subject, and the token's per-namespace roles or else its namespaces), synchronously and
with no query, so a synchronous caller can afford it on every request.

The digest binds who asked, never what they may read now: a grant removed after a page
was stored leaves the digest unchanged. Whatever serves stored content under a digest
checks each item against the caller's current access when it serves it.

## Invariants

- One `Coverage` class serves every answer (`tests/unit/test_read_envelope_ops.py`).
- A past-time block dumps exactly the keys it always has; a present-time block dumps no
  past-time key.
- Coverage never names an unread namespace and never counts content the caller cannot read.
- The summary sentence carries no code: every leg reason has words.
- A field of a read answer that repeats an envelope meaning under another name is listed
  with its reason in `tests/unit/test_read_envelope_ops.py`.

## Source entry points

- `server/core/read_envelope.py`: `Coverage`, `LegCoverage`, `SourceCoverage`, `Envelope`,
  `Applied`, `Cut`, `NextCall`, `finish_coverage`, `summary_sentence`,
  `principal_set_digest`.
- `server/core/past_time.py`: `build_coverage`, the past-time fields.
- `server/transport/next_render.py`: `Listing`, `render_next`.
- `server/auth/context.py`: `principal_of`.

## Related

- [Read envelope reference](../reference/read-envelope.md)
- [Past-time reads](../features/memory/past-time-reads.md)
- [Security](security.md)
