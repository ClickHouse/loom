# Moving orgs into another deployment

`loom instance export` writes one deployment's orgs into a bundle, and `loom instance
import` lands the bundle in another deployment that may already serve other teams, by a
plan the operator reviews first. Run both with the CLI where each deployment's servers
run, with their settings. To move a whole deployment onto new hosts, see
[moving a deployment](backup-and-recovery.md#moving-a-deployment) instead.

## What moves

| Moves                                                                                       | Stays behind                                                                                                                                    |
| ------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Memory namespaces, with their settings and per-type settings                                | Code-index and mirror namespaces, and collections: the target indexes the repositories again                                                    |
| Password accounts, with their argon2id hash, so the person signs in with their old password | Tokens, signing keys and the service accounts', bots' and connected accounts' credentials: the receipt lists each for its owner to set up again |
| Live grants, under the mapped subjects, with the import as `granted_by`                     | Pending join requests and revoked grants                                                                                                        |
| Groups the target org does not have, with their mapped members                              | Conversations, session briefs and tasks: the manifest counts them                                                                               |
| Blacklist entries, before any content                                                       | Knowledge sources with a remote: the manifest lists them to register again                                                                      |
| Memories: every live head, with its `created_at`, validity and attestation                  | Embeddings, caches, traces and rollups: the target builds them again                                                                            |
| Documents with their originals, embedded again by the target's embedder                     | The audit log and agent events                                                                                                                  |

Imported memories and documents carry `source_class=imported` and the importing command
(`process:cli:instance`) as `actor`. Memories reach vector search once the embedding
worker's next full pass embeds them (`LOOM_EMBEDDING_WORKER_ORPHAN_FULL_SCAN_SECONDS`).

## Procedure

1. Finish the source's erasures: the export refuses while one has not completed.
2. Stop writes to the source. The bundle holds the rows at the moment each section is
   read.
3. Export, on the source:

   ```bash
   loom instance export --org acme --out ./acme-bundle
   loom instance export --org acme --namespace notes --out ./notes-bundle
   ```

   With `--namespace`, the bundle carries that namespace's content and the account rows
   of every subject its grants and owner name, so the plan can place them. The bundle
   holds password hashes: it is written readable by its owner only, and is copied to the
   target the way a database dump is.

4. Plan, on the target. The dry run reads the target, prints each decision and refuses
   the plan while anything is unresolved:

   ```bash
   loom instance import --bundle ./acme-bundle --map map.yaml
   ```

   Each problem names the map entry that settles it, and the run prints those entries as
   YAML to copy into the map.

5. Apply the plan it printed. `--expect-plan` refuses to apply a plan that changed since
   the dry run, because the target or the map changed:

   ```bash
   loom instance import --bundle ./acme-bundle --map map.yaml --apply --expect-plan 5e25ef6da948b233
   ```

6. Hand out the receipt's `set_up_again` list, and register the repositories and
   knowledge sources the manifest's `left_behind` names.

## The map

```yaml
orgs: # source org: target org (default: the same name)
  acme: acme
sso_same_issuer: false # the source signed people in with this identity provider
namespaces: # "<org>/<namespace>": rule (default: create)
  acme/notes: { rename: notes-legacy }
  acme/lessons: { merge: lessons } # add grants: true to carry its grants too
  acme/scratch: skip
subjects: # "<org>/<subject>": rule
  acme/alice: u-alice-1a2b3c4d # the same person's account on the target
  acme/bob: { claim: bob-legacy } # a claimable account under another handle
  acme/sa:ci-1a2b3c: drop
```

- **Namespaces.** A namespace is created under its own name, or the name the map gives
  it. The plan refuses a name the target already holds (a namespace or a released alias)
  and a name of the form single sign-on gives a person; the apply also refuses a name
  that holds data with no namespace row.
  `merge` writes into an existing namespace through `memory.bulk_set`, so the blacklist,
  conflict surfacing, pinned peers and the skip of an unchanged restatement hold there;
  a merged row's `created_at` is the import's and its `valid_at` the source's. A document
  whose `source_uri` the target namespace already serves is left as it is.
- **Accounts.** An account lands as a claimable password account under its handle. The
  plan refuses a handle the target holds and an email any target account signs in with,
  proposing a new handle or the target account. Mapping an account onto a target account
  gives that account the source account's content and grants: map only the same person.
  A single sign-on account has no password to prove the person, so it needs a mapping,
  or `sso_same_issuer: true` when both deployments use the same identity provider, which
  also carries its links. An account the source revoked lands with no password.
- **Subjects.** A grant to an email stays a grant to that email: it admits whoever proves
  the address at sign-in on the target. `user:`, `agent:` and `group:` subjects are kept,
  except a group the target org already has, which needs a mapping. `sa:` subjects are
  dropped. Any other subject needs a mapping or `drop`.

## Running it again

An import that stops part way runs again with the same command. Before it creates a
namespace it writes an `instance.import` audit row naming the source namespace, and a
later plan reads that row as this source's landing, not as a collision. A run writes no
memory id the namespace has held, deleted ones included, and no document whose
`source_uri` it serves; a grant whose subject already holds that role or a higher one is
not written again.

## Related

- [Backup and recovery](backup-and-recovery.md): full backups, and moving a deployment
- [Single sign-on](sso.md#accounts): how a person claims a password account
