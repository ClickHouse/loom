# Bots that read as a person

A bot that serves many people (a help desk, a chat assistant, a review bot) reads Loom as
each person it answers, within its own roles, only after that person consented. The person
approves once; the bot then exchanges its key for tokens that last minutes. Each token is
the person's for what it may read and the bot's for who sent it, and every request checks
again that the bot, the person and the consent still stand.

## The consent

A bot registered with `delegation: consented` and its redirect URIs asks for a link
(`delegation.consent_link`) and sends it to the person. The authorization page the link
opens (`/oauth/delegate`) names the bot, its org, the namespaces it asks for with a role
on each, and the expiry: the bot's roles on the namespaces the person reads themself, each
at the lower of the bot's role and the person's, so a namespace the person cannot read is
not named. The consent records each namespace at the role shown, and no token carries a
role above it: each carries the lower of that role and the bot's role at its exchange. An
approval records a row of `loom.delegation_consents` (`server/auth/consent.py`), through
`governed_write`, and sends the browser back to the bot with a single-use code. A consent
is one row per version under its `consent_id`; a revoke writes the revocation of every
token whose parents name the consent before its tombstone version, so no token outlives
it.

## The tokens

The bot redeems the code at `/oauth/token` with a proof of its key (`private_key_jwt`),
the PKCE verifier and the redirect URI, all three checked against the code, which is spent
once. The answer is an access token and a refresh grant. With the refresh grant as
`subject_token` and a fresh proof of its key as `actor_token`, the bot exchanges for the
next access token (RFC 8693 token exchange).

The access token:

| Claim                        | Value                                                                                             |
| ---------------------------- | ------------------------------------------------------------------------------------------------- |
| `sub`, `creator`             | the person                                                                                        |
| `reads_as_creator`           | true: mirrored documents are read as the person                                                   |
| `act`                        | `{"sub": "sa:<bot>"}`, the party that holds the token (RFC 8693)                                  |
| `delegation_id`              | the consent                                                                                       |
| `parents`, `parent_subjects` | the consent, and the bot's subject, so revoking either ends the token                             |
| `ns_roles`, `ceiling_bound`  | the consent's namespaces, each at the lower of the role it records and the bot's live role        |
| `bot_flags`                  | the bot's narrowing flags: `verify_token` serves a read-only bot's token at viewer                |
| `exp`                        | `auth_delegation_token_ttl_s` after issue (300 s by default, at most 900), never past the consent |

The refresh grant and the code are artifacts signed by the keyring for audiences of their
own (`jwt.sign_artifact`): `verify_token` refuses both as bearers, and neither has a row.
The refresh grant names the bot, the person, the org and the consent, and outlives the
consent by `auth_delegation_max_days`, so a renewal of the consent never strands it: the
consent row, read at each exchange, decides whether a token is minted, never the grant's
own expiry. Each exchange also refuses a bot or person revoked since, a person whose
account is not active or not provisioned, and a bot that no longer reads as people. A read
that decides a redemption or an exchange and cannot be made now, one past its deadline or
shed included, answers 503 `temporarily_unavailable`, the OAuth error a client retries on.

Each redemption and exchange that mints an access token writes the audit row
`auth.delegation_token`, filed under `-` with the bot as its actor. Its subject names the
token's `jti`, the consent (`consent_id`) and the token's lifetime in seconds (`ttl_s`),
and not the person's address.

### Why `act` and not `impersonated_by`

A trusted caller acting for a person (`X-Loom-On-Behalf-Of`) sets `impersonated_by`, and
reads mirrored documents as nobody: the person never agreed to that service reading their
documents, and its reach is its own token's. A delegation token is the person's consent,
bounded by the bot's roles, so mirrors read as the person (`reader_identity.reader_subject`
returns the creator) and `impersonated_by` stays empty. The bot is named in `act` instead:
the request ledger records it in `impersonated_by` beside the person as `subject`, the rate
limiter keys on it (each bot's budget is its own, whoever it reads as), and `/v1/whoami`
reports `act` and `delegation_id`. A token delegated from a delegation token keeps `act`
and `delegation_id`, so it is checked the same way, and it never mints a service-account
token.

## Reach

A delegation token reaches a namespace where the consent, the bot's role and the person's
live grant all hold (`authz._check_delegated` with `ceiling_bound`), with one exception:
an org-readable code repository inside the bot's roles is read with no grant, as anyone in
the org reads it. The consent fixes the namespaces and their highest roles at approval;
the bot's roles are read again at each exchange; the person's grants are read at each request, so a grant revoked
narrows within the grant poll. Code reads follow the bot rule: a repository, the
org-readable ones included, is reached only inside the bot's roles, so the bot reads no
repository the person could read and the bot could not. A standard repository needs the
person to have joined it and a restricted one a direct grant, and a refusal of either
reads as a missing namespace with no hint about joining.

The token is served only where every call is gated by its grants: the op endpoint (over
HTTP and MCP), downloads, uploads, the assistant's chat route and the task-watch stream,
and `/v1/whoami` describes it. Every other bearer route refuses it 403 `AUTH_INSUFFICIENT`
with `reason: delegation_route` (`bearer.verify_bearer_header`, whose routes opt in with
`serves_delegation`): `/v1/me/*` (the person's tokens and their revocation, the sharing
summary, aliases, the default namespace), the admin routes and connecting an account act
for the caller with no namespace to bound, so the token would act there as the person past
the consent and the bot's roles. On the op endpoint, the ops that tell of the person's own
grants and requests are cut to the token's role map: `namespace.list_mine` names only the
namespaces the map names, `grants.pending_for_me` reads only the requests on those it names
at admin, and `namespace.browse` and `code.repos` report the person's grant or request, and
list a closed namespace to its member, only on the namespaces the map names. So the bot
learns nothing of a membership or a request outside the consent.

## Every request

`authenticate_token` checks a token that carries `act` in this order, each refusal a 401
`AUTH_INVALID` with its own `reason`:

1. The revocation list (loaded, as for every token) refuses a revoked consent (a parent), a
   disabled or replaced bot (a parent subject) and a person SCIM deactivated (the
   subject), on every replica within its poll: `revoked`.
2. SCIM provisioning (`scim.refuses_auth`) refuses a person the identity provider
   deactivated: `invalid`, its message saying the person is not actively provisioned.
3. `consent.verify`, after the bot flags, refuses every delegation token while
   `auth_delegation_enabled` is off, a bot whose row says it is no longer active
   (`authz.bot_ended`, kept `grant_cache_ttl_seconds` as for acted-for checks) before the
   revocation list has its cutoff, and a person whose account is no longer active
   (`delegation.creator_account_active`): `delegation_inactive`.

A read that cannot be made answers 503 `AUTH_UNAVAILABLE`, never the request: the checks
fail closed. The consent row is not read per request, and there is no consents cache:
everything that ends a consent reaches the revocation list first, so a cache would only add
a copy that can be stale. The row is read, strongly, at each exchange, which happens every
few minutes.

## What a write records

A delegation token whose bot holds writer on a namespace, where the person holds writer
too, writes under the person's subject as a process: the row's `actor` is
`process:<person>` (`provenance.writer_actor`, through `context.process_caller`), and its
`source_class` is what the op gives the person's own write. The bot is named in the request
ledger, as the ledger row's `impersonated_by` beside the person as `subject`, under the
same request id.

The subject is the person's because the person's consent and the person's live writer
grant are what admit the write: the bot adds no reach of its own, only a bound. So the row
is the person's wherever its subject is read: another reader sees whose memory it is, and
erasing the person erases it. Recorded under the bot's subject, it would read as a row no
person stands behind, and the bot's subject would stand where the identity tuple names
whose belief it is.

The kind is a process's because a program, not the person, made the call. Loom tells a
person from an agent by the actor's kind, and a person's acts are the ones an agent may not
take: setting document protection, its prefixes and the hidden passages agents read,
reading hidden text (`document_rules.require_person`), deciding drafts and proposals
(`reviewers.person`), and verifying a memory as a person. A `human:` actor would pass every
one of them, and the bot's writes would skip a namespace's Agent drafts review. As
`process:<person>`, the bot is judged as an agent everywhere, as a trusted caller acting
for the person is, while the row still names the person. The person's own reads name it
as written by `process:<person>`, which tells them an agent wrote it under their consent.

## Rolling upgrades and rollback

A build before the delegation gate migration knows no `act` claim and would serve a
delegation token as the person's own child token, without the bot and without these
checks. So code redemption and exchange answer 503 `temporarily_unavailable` with
`Retry-After: 30` until every live process runs the migration (`machines.fleet_at`), and
`unauthorized_client` while `auth_delegation_enabled` is off. A rollback past this build
first turns the setting off and waits 15 minutes, the longest a delegation token lives
(`consent.TOKEN_TTL_MAX_S`), since `auth_delegation_token_ttl_s` may have been lowered
after a token was minted: every delegation token is then refused or expired, and the
consents and refresh grants wait for the newer build
([rolling upgrades](rolling-upgrades.md), rule 627).

## Rejected alternatives

- **The bot holds tokens the person minted.** A token the person hands over lasts as long
  as it was minted for, is not bound to the bot's key, and carries the person's whole
  reach rather than the bot's roles; a leaked one is the person's.
- **Attribution acting-for.** A trusted caller naming the person per request reads with its
  own claim, so the person consented to nothing and mirrors must read as nobody; the strict
  mode bounds it by the person's grants but still never reads mirrors as them.
- **Tokens at the bot's live role alone.** The person's live grant would still bound every
  token, but a bot raised to writer after a person approved it to read would then write as
  them: the page asks the person to let the bot read or act at the roles it shows, and the
  consent holds the bot to them.
- **Opaque codes and refresh grants with rows.** A row per code and grant needs its own
  erasure, expiry and replica-wide reads. The signed artifacts carry what the exchange needs,
  a code is spent once through the claim store, and the consent row stays the one authority.
  The cost: retiring the signing key that signed a refresh grant ends it, and its person
  approves again through a new link.
