# Copy rules

A copy rule is a namespace's saved criteria for copying memories into it from another namespace of the same org. It names the source namespace, typed conditions, the person who owns it and whether it is enabled. This page describes what a rule stores, who may save, list and delete one, the table, erasure and the rolling-upgrade gate.

A stored rule copies nothing: it is configuration, and no operation reads a rule to select or write memories.

## Where a rule lives

A rule belongs to the namespace it writes into, the destination. The destination's role checks govern it: the transport authorizes `(org, namespace)` for each of the three operations, a viewer of the destination reads what feeds it, and its administrators delete a rule they do not want.

The source is named by `from_namespace` and is in the same org: the operations take one `org` field. A rule keeps its source for its whole life. A save that names another source is refused with 409 `PRECONDITION_FAILED`, and the owner deletes the rule and saves another.

Neither end is a collection, a personal collection, or the namespace of a document mirror or a code store, and a rule never reads the namespace it writes into. Each of those is a 422 `VALIDATION_FAILED`.

## Conditions

Every condition a rule states must hold for a memory to be selected.

| Condition             | Selects                                                                                               |
| --------------------- | ----------------------------------------------------------------------------------------------------- |
| `memory_type`         | Memories of that type. `profile` and `definition` are refused.                                        |
| `key_prefix`          | Memories whose key starts with the prefix, at most 256 characters.                                    |
| `tags_all`            | Memories carrying every tag listed, at most 50.                                                       |
| `tags_any`            | Memories carrying at least one tag listed, at most 50.                                                |
| `pinned`              | Pinned memories. Only `true` is accepted.                                                             |
| `verified`            | Verified memories. Only `true` is accepted.                                                           |
| `updated_within_days` | Memories updated within that many days, 1 to 3650. It narrows a rule and does not make one by itself. |
| `agent`               | Memories one agent label of the source wrote. It narrows a rule and does not make one by itself.      |

A rule states at least one of the first six, so it never selects a whole namespace or everything one agent wrote. `memory_type`, `key_prefix`, `tags_all` and `tags_any` have the meaning of the same fields of a `memory.apply` filter.

An unknown condition is refused. The conditions are stored as JSON with only the stated fields, the tags sorted and without repeats, and the keys in order, so two bodies that select the same memories store the same text.

A rule whose stored conditions this build cannot parse, such as one that a later build saved with a condition this build does not know, is listed with `readable: false` and its conditions as stored. This build treats it as selecting nothing: reading the conditions it does know would select more than the owner saved.

## Operations

| Operation                 | Role   | Does                                                                                              |
| ------------------------- | ------ | ------------------------------------------------------------------------------------------------- |
| `memory.copy_rule.set`    | writer | Stores a rule, or replaces the caller's own. The whole rule is sent: `enabled` left out is false. |
| `memory.copy_rule.list`   | viewer | Lists the namespace's rules by `rule_id`, or the one named. An unknown id answers an empty list.  |
| `memory.copy_rule.delete` | writer | Deletes a rule. No memory is deleted.                                                             |

All three are experimental. Over MCP, `memory.copy_rule.list` is called by name through `loom_op`; `set` and `delete` answer `OP_NOT_ON_MCP`, because a person saves and deletes a rule. The dashboard has no page for copy rules. A token whose read scope is narrowed below the namespace is refused all three.

### Who may save

`memory.copy_rule.set` checks, in this order:

1. The body: `rule_id` is 1 to 64 characters of lowercase letters, digits, `_` and `-`, starting with a letter or a digit; the conditions and the two namespace names pass the rules above. Otherwise 422 `VALIDATION_FAILED`.
2. The caller is a signed-in person: a token with a subject that is not a service account. Otherwise 403 `AUTH_INSUFFICIENT`. A deployment with sign-in off has no person, so it stores no rule.
3. Every live replica runs a build that knows the table (see [rolling upgrades](#rolling-upgrades)). Otherwise 503 `OVERLOADED` with a 30-second retry.
4. The caller can read the source namespace. Otherwise 403 `AUTH_INSUFFICIENT`, with the same answer whether the source exists or not.

The rest runs under one deployment-wide claim for the destination namespace, which `delete` takes too, so two saves of one id are ordered and the second reads the first's row. A claim that is not free within five seconds answers 503 `OVERLOADED`.

| Stored row for the id       | Answer                                                                                                                                                         |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| None                        | Stored with revision 1, owned by the caller. A namespace that already holds 100 live rules answers 409 `PRECONDITION_FAILED`.                                  |
| Live, owned by someone else | 403 `AUTH_INSUFFICIENT`.                                                                                                                                       |
| Live, owned by the caller   | The revision rises by one when the conditions differ, and stays when only `enabled` changes. An identical body writes nothing. Another source is refused, 409. |
| Deleted                     | Stored anew above the deleted rule's revision, owned by the caller.                                                                                            |

A revision number names one set of conditions for the life of the id. The answer is the stored rule and `revised`, which is true when the call stored a new revision.

The owner is the token's subject, never a field of the body.

### Who may list

Every viewer of the destination reads each rule's source name, conditions and owner. The owner, who reads both namespaces, chose to name the source in the destination.

### Who may delete

The rule's owner, or an administrator of the destination. An administrator may be a service account: stopping what feeds a namespace needs no person. Another caller is refused with 403 `AUTH_INSUFFICIENT`, an id the namespace never held answers 404 `RESOURCE_NOT_FOUND`, and a rule already deleted answers `deleted: false`.

## Storage

`loom.memory_copy_rules` is a `ReplacingMergeTree(version)` keyed by `(org, namespace, rule_id)`, with no partition and no TTL. It is in ClickHouse under both storage authorities. A row holds the revision, the owner, `enabled`, the source namespace, the conditions, when the rule was saved first and when it last changed, and a tombstone time for a deleted rule.

Every read is a `FINAL` read on the full sort-key prefix with sequential consistency, and no read is cached, so a pause or a delete holds at the next call on every replica. A namespace holds at most 100 live rules. A save is three reads and one insert, four reads for a new rule, which also counts the namespace's live rules. A list is one read.

The table is not counted when a namespace's name is checked for reuse. A rule a later owner of the name finds copies nothing, and any administrator of the namespace deletes it.

## Erasure

A namespace erasure deletes every rule stored in an erased namespace and every rule that reads from one, tombstones included, in the saga step `copy_rules.delete`. The step is the last of the namespace steps, so a rule saved while the saga ran is deleted by it. A save is not fenced against an erasure of its namespace: a rule stored after the step is configuration with no memory content, which the next erasure or an administrator's delete removes.

A row holds namespace names, typed conditions and a principal's subject, and no memory value, so the residue census does not count the table. A user erasure leaves `owner`, a principal's identifier, in place.

## Rolling upgrades

The migration that creates `loom.memory_copy_rules` is additive. A replica of the previous build answers the three operations as unknown and has no erasure step for the table, so `memory.copy_rule.set` stores nothing until every live replica, in every deployment on the store, runs that migration: no rule exists while an older build can run an erasure. `list` and `delete` are not gated.

A rollback leaves the stored rules in place and unused. See the copy rules rule in [rolling upgrades](rolling-upgrades.md#the-rules).

## Source entry points

- `server/memory/api/ops_copy_rules.py`, `server/memory/api/models_copy_rules.py`: the operations and their wire models.
- `server/memory/app/copy_rules.py`: the handlers and the fleet gate.
- `server/memory/domain/copy_rules.py`: the conditions and the stored form.
- `server/memory/store/copy_rules.py`: every statement on the table.
- `server/erasure/store/steps_ledgers.py`: the erasure step.

## Related

- [Namespaces and sharing](../features/namespaces-and-sharing.md#copy-rules)
- [Without the dashboard](../guides/without-the-dashboard.md)
- [Storage layout](storage-layout.md)
