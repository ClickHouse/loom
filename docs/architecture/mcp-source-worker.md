# MCP source worker

The source worker is a separate process that reads one selected resource from a remote
MCP server for a caller Loom has authorized. It holds the upstream credentials; Loom
holds none of them and sends none of its own to the remote server. This page states the
contract between the two. Running the worker is in its
[README](../../source_worker/README.md).

## Trust boundary

The worker contains no Loom server, database client or indexing code. It serves two
routes on a private Unix socket behind a TLS proxy that admits only the Loom service:
`POST /v1/live` returns the document, and `POST /v1/check-access` returns its content
digest and fetch time without the body. Neither route takes a query string or a body:
the worker answers either with `400` and `invalid`, and the proxy refuses them first
with its own non-JSON error page, whose statuses the
[README](../../source_worker/README.md#resource-profile-and-credential-example) lists.

Each request carries one grant: an Ed25519-signed token from a pinned issuer that lives
at most 30 seconds. It names the worker, the operation, the requester, the
organization, the connection and its generation, the approved profile digest and the
selected resource, and the worker refuses one whose fields disagree with its own
identity or the connection record. The grant also carries the namespace, source and
selection generation, which only the issuer can check: it must check them, the
selection and the requester's authority before it issues a grant and again before it
delivers a result. A grant never authorizes a stored write.

## Credentials

The worker reads each connection's record from a KV v2 credential backend, under the
worker id and the opaque connection id. The record binds the owner, organization,
profile and generation, and the generation must equal the secret's current version, so
rotating or revoking the secret ends every grant made for the old one. A deleted or
destroyed version, a missing record and an expired bearer token answer `reconnect`; a
revoked or mismatched record answers `denied`. Credentials are rotated and revoked at
the backend, never copied into a Loom registration.

## Reads

A profile fixes the endpoint, its HTTPS citation origins, the bearer audience, the
transport limits and how a read maps onto MCP: `resources/read`, or one operator-approved
tool whose arguments and result paths the profile declares. Tool descriptions and
annotations are not trusted, and no model chooses an operation. The worker resolves the
endpoint itself, refuses non-global addresses and pins the connection to the address it
checked.

The worker checks the connection record when a read starts, before each upstream HTTP
request and around each MCP operation. After a failed read that did not time out it
checks once more, so a revocation that landed during the read is reported as the
refusal it is, not as the upstream error it caused; a read past its deadline answers
`timeout`. Each limit (content and wire bytes, requests, pages, time) ends the read
with a fixed status and no upstream text: `unsupported`, `unavailable`, `timeout`,
`overloaded`, `reconnect` or `denied`.

A profile digest covers every parsed field and default, so a worker version that adds a
field or changes a default, like a profile edit, changes the digests that records and
grants are bound to. Each record and grant names one digest, so reads are refused as
`denied` from the moment the records are rewritten until the new version serves: an
upgrade that changes digests is a short read outage, which the README's procedure
keeps to the switch itself.

## What it does not do

The worker runs no local server commands, acquires no OAuth grant, refreshes no token and
keeps no copy of a document after it replies. It does not index, store or cache what it
reads, and it does not log request or document content.
