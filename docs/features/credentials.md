# Credential inventory

Loom lists every credential it stores, and every credential it reads through by
reference, to the admins who answer for it. A row shows the credential's kind, owner,
holder, verified scope, last verification, rotation age and uses. It never shows the
credential's plaintext or its stored text. Its age comes from the stored token's creation
time and its root from which key verifies the token, and neither opens the value.

The owner is the subject the credential's row names: a source's owner where it has one, a
connected account's owner, the subject that registered a tracker source or a query-history
registration, or the bot a key belongs to. For a repository, a push source or a live
registration it is the last subject to write that row, which a change to the holder's
other settings also moves.

## What is listed

- **Sealed values.** Each value Loom seals at rest: a document source's credential, a push
  source's secret, a repository's token, a live registration's credential, a query-history
  registration's password, a connected account's token, a tracker source's password, an
  org's sign-in connection secret, and the deployment's signing keys, model-provider
  configuration and analysis service secrets.
- **References.** A source synced through a sync-worker profile names that profile on its
  own row, by worker subject and profile digest; a profile has no row of its own. Each
  read-service connection has a row naming its worker, connection and generation, with the
  sources of its collection that read through it. The operator's secret store keeps both
  values, so a reference row has no age.
- **Bot keys and delegations.** Each active bot's key, of which Loom keeps only the public
  half, and each live delegation a person gave a bot.
- **Tracker sources.** Each tracker source, with its fed namespaces as its uses. A source
  in contract mode also names its feed's credentials, which the operator who runs the feed
  keeps and Loom never reads, and the feed's last run. A binding on Loom's store is listed
  only while it keeps the credential of the external database it switched from, for
  switching back, and names no feed.

A sealed value the reseal walks but that is no credential (a crawl's checked claim, an
account's address, a rebuild's progress, a sign-in session's refresh token, a held span or
its key) is never listed. Nor is a value kept for no use: a retired signing key, a retired
audit key in the day it keeps its private half, a model configuration a later save
replaced, or a retired assistant's provisioning. The reseal still seals each of them again.

## Who sees which credential

Each credential has an owning scope, the scope it was created in:

- a namespace, for a source's, push source's, repository's, live registration's and
  query-history registration's credential, and for a read-service connection the collection
  its account was made in (for a record the operator wrote, the collection of the sources
  that name it);
- the org, for a connected account, a bot key, a delegation, a tracker source's password
  and a sign-in connection's secret;
- the deployment, for the signing keys, the model-provider configuration and the analysis
  service secrets.

A row is listed to the org's admins when the org owns it, to every admin whose view holds
its owning namespace or the namespace of one of its uses, and a deployment-owned row to a
platform admin on `/v1/admin/credentials.list`, which no other caller reaches and which
lists no org's rows. A bot key is listed to the org's admins alone, never to a namespace
admin. A delegation is listed, as `delegation.list` lists it, to each admin whose view holds
one of its namespaces. No other caller learns that the row exists: it is not counted, does
not shorten a page and never names a cursor.

An org admin's view is the org less the restricted namespaces hidden from it, the
collections it may not read and the repositories its reach does not cover; a namespace
admin's is the namespaces it administers. Each row shows only the uses, the verified scope
and the verifications inside the reader's view. An org admin sees a bot key's roles on the
namespaces in its view.
When the view cannot be told, or a read it needs failed and cut it, no namespace-owned row
and no delegation is listed, and the other rows show no use and no scope.

Every view prints the same line above its rows:

> Uses are shown only within your view; a credential shown with no use may be used outside it.

## Age and rotation

A sealed value's rotation age counts from when it was sealed, read from the value's own
header without opening it. A reseal (`loom secrets reseal`) keeps that time, so it is not
a rotation; a replaced value starts again. A connected account's age counts from when it
was connected or reconnected, since each provider refresh reseals its token. A
delegation's counts from its consent. References and bot keys have no age. A signing key's
rotation retires the old key, and a saved model configuration replaces the last one, which
takes the old value off the list and out of the count.

With `credential_max_age_days` above 0, a credential older than that is marked overdue,
and the hourly count raises [`LoomCredentialRotationDue`](../operations/alerts.md#loomcredentialrotationdue).
"Sealed under" names the root secret a sealed value opens under: the sealing root, or
the previous one during a rotation, which a reseal moves it off. A value that opens under
neither has to be entered again.

## How each credential goes

Each row names how its kind's credential goes:

| Kind                                                           | How it goes                                                                                                                                                                                                                               |
| -------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source`, `push_source`                                        | Goes when its source is retired (knowledge.source.remove).                                                                                                                                                                                |
| `repository`                                                   | Goes when its repository is removed (code.repo.remove).                                                                                                                                                                                   |
| `live_registration`                                            | Goes when its registration is removed (live.source.remove).                                                                                                                                                                               |
| `query_history_registration`                                   | Goes when its registration is removed (knowledge.query_history.remove).                                                                                                                                                                   |
| `tracker_source`                                               | Goes when the tracker source is removed (tracker.source.remove), by an admin of every namespace it feeds; one the deployment's configuration defines, by the operator. A tracker feed's credentials go by the operator who runs the feed. |
| `connected_account`                                            | Goes when its owner disconnects it (connection.disconnect) or its owner is revoked (SCIM deactivation, /v1/admin/revoke_subject, loom revoke-token --subject).                                                                            |
| `read_service_connection`                                      | Goes when its owner disconnects it (knowledge.source.worker_disconnect) or its owner is revoked; a record the operator wrote, by the operator at the worker's credential backend.                                                         |
| `delegation`                                                   | Goes when it expires, when the person or an admin revokes it (delegation.revoke), when a platform admin disables the bot (/v1/admin/bots.disable), or when an erasure of the person ends it.                                              |
| `bot_key`                                                      | Goes when a platform admin disables the bot (/v1/admin/bots.disable) or an operator runs loom bot disable.                                                                                                                                |
| `sign_in_connection`                                           | Goes when an org admin deletes the sign-in connection (org.sso.delete with its connection_id, from the API, an SDK or loom call); no dashboard page holds it.                                                                             |
| `signing_key`, `model_provider`, `service_secret`, `audit_key` | Rotated or replaced only, by a platform admin or the operator.                                                                                                                                                                            |
| `embedding_route`                                              | Goes when an org admin clears the org's embedding route (org.set_embedding_endpoint with an empty base_url) or a platform admin clears it (/v1/admin/embedding_endpoint.set), or when the org is deleted.                                 |

A source's row that names a sync-worker profile adds: The profile is replaced in the
operator's secret store.

A removed repository or tracker source is never listed, even while its removed row still
holds a value, which `loom secrets reseal` clears.

## Where to use it

- `credentials.list` ([reference](../reference/operations/credentials.md#credentialslist)):
  on the dashboard under Users → Credentials, for org and platform admins, where each holder
  links to its page, and on the pages where namespace admins manage a source, a live
  registration, a query-history registration, a repository or a tracker source; or
  `loom call credentials.list`. A platform admin lists the deployment's own rows on
  `POST /v1/admin/credentials.list`, which takes the op's body without `scope`. Not an
  MCP tool.
