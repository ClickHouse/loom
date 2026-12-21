# Bots that read as a person

A bot that serves many people (a help desk, a chat assistant, a review bot) reads Loom as
each person it answers, within its own roles, only after that person consented. The person
approves once; the bot then exchanges its key for tokens that last minutes. Each token is
the person's for what it may read and the bot's for who sent it, and every request checks
again that the bot, the person and the consent still stand.

## The consent

A bot registered with `delegation: consented` and its redirect URIs asks for a link
(`delegation.consent_link`) and sends it to the person. The authorization page the link
opens (`/oauth/delegate`) names the bot, its org, the namespaces and roles it would read as
the person, and the expiry, cut to what the person may read: a restricted namespace the
person holds no grant on is not named. An approval records a row of
`loom.delegation_consents` (`server/auth/consent.py`), through `governed_write`, and sends
the browser back to the bot with a single-use code. A consent is one row per version under
its `consent_id`; a revoke writes the revocation of every token whose parents name the
consent before its tombstone version, so no token outlives it.

## The tokens

The bot redeems the code at `/oauth/token` with a proof of its key (`private_key_jwt`),
the PKCE verifier and the redirect URI, all three checked against the code, which is spent
once. The answer is an access token and a refresh grant. With the refresh grant as
`subject_token` and a fresh proof of its key as `actor_token`, the bot exchanges for the
next access token (RFC 8693 token exchange).

The access token:

| Claim                                   | Value                                                                                  |
| --------------------------------------- | -------------------------------------------------------------------------------------- |
| `sub`, `creator`                        | the person                                                                             |
| `reads_as_creator`                      | true: mirrored documents are read as the person                                        |
| `act`                                   | `{"sub": "sa:<bot>"}`, the party that holds the token (RFC 8693)                       |
| `delegation_id`                         | the consent                                                                            |
| `parents`, `parent_subjects`            | the consent, and the bot's subject, so revoking either ends the token                  |
| `ns_roles`, `ceiling_bound`             | the consent's namespaces at the bot's live role in each (viewer for a read-only bot)   |
| `exp`                                   | `auth_delegation_token_ttl_s` after issue (300 s by default, at most 900), never past the consent |

The refresh grant and the code are artifacts signed by the keyring for audiences of their
own (`jwt.sign_artifact`): `verify_token` refuses both as bearers, and neither has a row.
The refresh grant names the bot, the person, the org and the consent, and outlives the
consent by `auth_delegation_max_days`, so a renewal of the consent never strands it: the
consent row, read at each exchange, decides whether a token is minted, never the grant's
own expiry. Each exchange also refuses a bot or person revoked since, a person whose
account is not active or not provisioned, and a bot that no longer reads as people.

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
live grant all hold (`authz._check_delegated` with `ceiling_bound`). The consent fixes the
namespaces at approval; the bot's roles are read again at each exchange; the person's
grants are read at each request, so a grant revoked narrows within the grant poll. Code
reads follow the bot rule: a repository, the org-readable ones included, is reached only
inside the bot's roles, so the bot reads no repository the person could read and the bot
could not.

## Every request

`consent.verify` runs in `authenticate_token` for a token that carries `act`, after the
revocation list and the bot flags:

- the revocation list (loaded, as for every token) refuses a revoked consent (a parent), a
  disabled or replaced bot (a parent subject) and a deactivated person (the subject), on
  every replica within its poll;
- `auth_delegation_enabled` off refuses every delegation token;
- the bot's row (`authz.bot_ended`, kept `grant_cache_ttl_seconds` as for acted-for
  checks) refuses a disabled bot before the revocation list has the cutoff;
- the person's account (`delegation.creator_account_active`) refuses a deactivated person.

A refusal answers 401 with `reason: delegation_inactive`, and a read that cannot be made
answers 503 `AUTH_UNAVAILABLE`, never the request: the checks fail closed. The consent row
is not read per request, and there is no consents cache: everything that ends a consent
reaches the revocation list first, so a cache would only add a copy that can be stale. The
row is read, strongly, at each exchange, which happens every few minutes.

## Rolling upgrades and rollback

A build before the delegation gate migration knows no `act` claim and would serve a
delegation token as the person's own child token, without the bot and without these
checks. So code redemption and exchange answer 503 `temporarily_unavailable` with
`Retry-After: 30` until every live process runs the migration (`machines.fleet_at`), and
`unauthorized_client` while `auth_delegation_enabled` is off. A rollback past this build
first turns the setting off and waits `auth_delegation_token_ttl_s`: every delegation
token is then refused or expired, and the consents and refresh grants wait for the newer
build ([rolling upgrades](rolling-upgrades.md), rule 593).

## Rejected alternatives

- **The bot holds tokens the person minted.** A token the person hands over lasts as long
  as it was minted for, is not bound to the bot's key, and carries the person's whole
  reach rather than the bot's roles; a leaked one is the person's.
- **Attribution acting-for.** A trusted caller naming the person per request reads with its
  own claim, so the person consented to nothing and mirrors must read as nobody; the strict
  mode bounds it by the person's grants but still never reads mirrors as them.
- **Opaque codes and refresh grants with rows.** A row per code and grant needs its own
  erasure, expiry and replica-wide reads. The signed artifacts carry what the exchange needs,
  a code is spent once through the claim store, and the consent row stays the one authority.
