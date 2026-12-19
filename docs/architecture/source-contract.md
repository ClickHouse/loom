# Source contract

A source's contract says what its reader can prove about the upstream, what the
upstream's terms let Loom keep, which read mode follows from both and an admin's choice,
and how stale each of its four clocks may get. This page covers the capability words and
how a qualification report proves them, the terms, the mode ladder and its step-down
rule, the quality tiers, the four clocks and the words each native kind declares.

The contract is pure code with no I/O and no settings: a caller passes the bounds it
reads. `loom knowledge source worker-capabilities` prints its eight worker words in
contract order. No path stores a qualification report, serves by mode, computes a
clock's state or opens a deletion incident, so a source reads as its kind and its
settings decide.

## Capability words

A reader declares the words it holds for each data set (a channel, a repository, a
table). A word holds when the reader does what the table says, and only a qualification
report proves it ([proof](#proof)).

| Word                   | Held when the reader                                                                        |
| ---------------------- | ------------------------------------------------------------------------------------------- |
| `listing`              | enumerates the data set's items page by page, and a cursor resumes after the last page read |
| `search`               | has the upstream answer a query over the data set                                           |
| `revisions`            | reads a revision on each item, so an unchanged item is not read again                       |
| `removal_evidence`     | reads the upstream's report that an item was removed, so a copy is retired on proof         |
| `subscriptions`        | receives the upstream's change notices for the data set                                     |
| `list_changes`         | lists what changed since a cursor, so a turn reads only the changes                         |
| `complete_enumeration` | lists everything its credential can read, so an item missing from a full listing is gone    |
| `document_permissions` | reads who may see each item, so each copy carries its access list                           |
| `identities`           | resolves the upstream's user ids to people, so an access list names principals Loom knows   |
| `service_auth`         | reads with a service credential no person owns                                              |
| `live_ops`             | answers a governed read at request time                                                     |
| `relations`            | reports typed links between items                                                           |
| `facets`               | reports typed field values on items                                                         |

The first eight are the words the worker's capability read answers, in the same order
(`WORKER_WORDS`); the [worker boundary](mcp-source-worker-boundary.md#what-a-server-supports)
has the rule for each of them.

### Proof

A word is proven only by a qualification report run against the source's current spec
digest. A declared word with no such report proves nothing, so a mode never rises on a
claim nobody checked. A stored report has:

| Field         | Holds                                                                       |
| ------------- | --------------------------------------------------------------------------- |
| `spec_digest` | the digest of the spec the report ran against: 64 lowercase hex characters  |
| `stage`       | `offline`, `live`, or `release` for a native kind proven in CI              |
| `api_version` | the upstream API version the report ran against                             |
| `results`     | at most 64 results, each a `word`, an `outcome`, a `reason` and a `fixture` |
| `ran_at`      | when the report ran, with its time zone                                     |

An outcome is `proven`, `failed` or `not_claimed`, and each text holds at most 200
characters. A report with a missing or mistyped field, an unknown word, stage or
outcome, a naive time or too many results does not parse, and the source reads as
having an unreadable report. A key the parser does not know is ignored.

Each word then has a state: declared, proven, when it was proven, and a reason.

| Reason          | When                                                                     |
| --------------- | ------------------------------------------------------------------------ |
| empty           | proven, or not declared                                                  |
| `no_report`     | the source has no report                                                 |
| `unreadable`    | the stored report does not parse                                         |
| `other_digest`  | the report ran against another spec digest, or the source has no digest  |
| `not_claimed`   | the report has no result for the word, or a result that is `not_claimed` |
| `failed:<rule>` | a result for the word failed, naming the rule it broke                   |
| `partial`       | proven, and the kind holds the word in part (`PARTIAL_WORDS`)            |

A word with several results is proven only when every one of them is `proven`, and any
`failed` result fails it.

## Terms

A source's terms are one of `allowed` (copies with no bound), `bounded` (copies kept for
a number of days) or `forbidden` (no copies). An admin may tighten the spec's terms and
never loosen them: `tighter_terms` keeps the stricter of the two, and of two bounded
terms the fewer days.

## Modes

Each data set reads at one rung of a ladder, lowest first:

| Rung         | Serves                                         | Needs, any one set                                                                                  |
| ------------ | ---------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `none`       | nothing from the source                        | nothing                                                                                             |
| `live`       | a read at request time                         | `live_ops`                                                                                          |
| `cache(ttl)` | a read at request time, kept for `ttl` seconds | `live_ops`                                                                                          |
| `rolling(N)` | copies kept for `N` days                       | `listing`                                                                                           |
| `index`      | indexed copies kept in step                    | `listing`, `list_changes`, `removal_evidence`; or `listing`, `list_changes`, `complete_enumeration` |

Two words join a rung's every set. `service_auth` joins `rolling` and `index` when a team
credential reads the source; a person's own namespace, or a reader that needs no
credential, does not need it. `document_permissions` joins every rung that keeps copies
(`cache`, `rolling` and `index`) when the items carry their own permissions. A rung is
provable when every word of one of its sets is declared by the data set and proven;
`none` always is.

Three ceilings bound the mode:

- The capability ceiling is the highest provable rung.
- The terms ceiling is `live` for `forbidden` terms, `rolling(N)` for terms bounded to `N`
  days and `index` for `allowed` terms.
- The admin's choice, when there is one.

The computed mode is the lowest of the three. Of two ceilings on one rung, the shorter rolling
window or cache TTL is lower. When the lowest is not provable, the mode steps down to the
highest provable rung below it, ending at `none`. Terms that forbid copies with
`live_ops` unproven therefore give `none`, never a copy. Terms bounded to 30 days over a
data set that proves `index` give `rolling(30)`, and an admin's `rolling(7)` under them
gives `rolling(7)`. An admin's choice off the ladder, such as `delegated`, cannot be
ranked against the other two, so it bounds the mode at `none`. `Mode.missing` names the
unproven words of the cheapest way one rung above the capability ceiling.

An admin's choice is checked before it is kept (`check_choice`): `delegated` is reserved
and refused (`ModeNotBuilt`); a rung none of whose sets holds is refused naming the
missing words of its cheapest set (`RungUnproven`); and a choice above the lower of the
capability and terms ceilings is refused (`RungAboveCeiling`), by the same order as the
computed mode: `rolling(60)` under a `rolling(30)` ceiling is refused, and so is a
`rolling` choice with no window. A kept choice is therefore always provable and computes
as itself.

### Quality tiers

| Mode         | Tier                                                               |
| ------------ | ------------------------------------------------------------------ |
| `index`      | `indexed_mirrored` for a mirrored source, else `indexed_namespace` |
| `rolling(N)` | `rolling`                                                          |
| `cache(ttl)` | `cached`                                                           |
| `live`       | `live`                                                             |
| `none`       | `fetch_only` when an address can still be fetched, else none       |

## The four clocks

Each clock compares the time of its evidence with its bound, in seconds. `default_bounds`
gives each clock's default from the values its caller passes, and `clock_state` gives
its state:

| Clock             | Evidence                                                 | Default bound                                                                 | Past the bound                                                                              |
| ----------------- | -------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `content`         | the last sync                                            | three times the caller's `sync_interval_s`                                    | `behind`                                                                                    |
| `permissions`     | the last complete access listing                         | the caller's `acl_stale_s`                                                    | `withheld`                                                                                  |
| `discoverability` | the last observation of the groups the access lists name | the caller's `acl_stale_s`                                                    | `withheld`                                                                                  |
| `deletion`        | the last complete listing, which shows what is gone      | the caller's `deletion_max_s`, or its `worker_withhold_s` for a worker source | `withheld` when the caller passes `always_withhold` or the `withhold` action; else `behind` |

A clock within its bound is `current`. A clock the caller marks as not applying is
`not_applicable`: discoverability for a source with no group grants, for example.
Evidence that cannot be read, a bound of zero or less, or a time more than 300 seconds
ahead counts as past the bound, so an unknown clock never reads `current`.
`deletion_incident` is true past twice the deletion bound, or when the deletion evidence
cannot be read.

`tighter_bounds` keeps, per clock, the smaller of the spec's bound and a positive admin
value, so an admin may tighten a bound and never loosen it. `clamp_deletion` caps a
declared deletion bound at the caller's `deletion_max_s`.

## Native kinds

Each native kind declares a fixed set of words (`NATIVE_WORDS`). A word it holds in
part is proven with reason `partial`. The freshness target is the p95 time from an
upstream change to a searchable copy that the kind aims for: a reporting target, apart
from the content clock's bound.

| Kind         | Declares                                                                                                                                                              | In part      | Freshness target |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------ | ---------------- |
| `slack`      | `listing`, `revisions`, `removal_evidence`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops`                  | —            | 30 minutes       |
| `linear`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops` | `identities` | 30 minutes       |
| `notion`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `service_auth`, `live_ops`                                                               | `listing`    | 1 hour           |
| `gdrive`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops` | —            | 30 minutes       |
| `recording`  | none                                                                                                                                                                  | —            | —                |
| `repository` | `listing`, `revisions`, `removal_evidence`, `list_changes`, `complete_enumeration`, `service_auth`                                                                    | —            | 1 day            |

The `slack` row is a private channel's. A public channel's items are namespace-wide, so
it needs no `document_permissions`.

## Source entry points

- `server/knowledge/domain/source_contract.py`: `Word`, `WORDS`, `WORKER_WORDS`,
  `parse_report`, `capabilities_from`, `Capabilities`, `Terms`, `tighter_terms`,
  `LagBounds`, `default_bounds`, `tighter_bounds`, `clamp_deletion`, `DataSet`,
  `Contract`, `NATIVE_WORDS`, `PARTIAL_WORDS`, `FRESHNESS_TARGET_S`.
- `server/knowledge/domain/modes.py`: `Rung`, `ORDER`, `REQUIRES`, `required`,
  `provable`, `capability_ceiling`, `terms_ceiling`, `mode_for`, `mode`, `check_choice`,
  `quality_tier`, `clock_state`, `deletion_incident`.
- `server/cli/knowledge_source.py` (`_show_capabilities`): the worker words in order.

## Invariants

- A word is proven only by a report for the source's current spec digest; a declared
  word alone proves nothing.
- The computed mode ranks at or below each of the three ceilings and sits on a provable
  rung.
- An admin tightens terms and bounds and never loosens them.
- A clock whose evidence cannot be read is past its bound.
- `WORKER_WORDS` equals the fields of `WorkerCapabilitiesOutput`, `WorkerCapabilityWords`
  and the worker's `CapabilityReport`, in order (`tests/unit/test_source_contract.py`).

## Related

- [Document sources](document-sources.md)
- [Worker boundary: what a server supports](mcp-source-worker-boundary.md#what-a-server-supports)
- [Source governance](source-governance.md)
- [Source cards](../features/knowledge.md#source-cards): an admin's description, tags and
  authority grade of a source, and the lint that checks them
