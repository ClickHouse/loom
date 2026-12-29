# Bots that read as a person

A bot that serves many people (a help desk, a chat assistant, a review bot) reads Loom as
each person it answers, within its own roles, only after that person consented, or after an
org admin consented for a group the person is in. The person approves once, or not at all
under a group consent; the bot then exchanges its key for tokens that last minutes. A
[public client](#public-clients) holds no key: the person approves it when they sign in to
it, and it refreshes its tokens with a rotating refresh token while that consent stands.
Each token is the person's for what it may read and the bot's for who sent it, and every
request checks again that the bot, the person and the consent still stand.

## The consent

A bot registered with `delegation: consented` and its redirect URIs asks for a link
(`delegation.consent_link`) and sends it to the person. Before it offers that step, the
bot can ask `GET /v1/whoami?delegation=true` on its own token whether it may. The
deployment can issue links when delegation is on and it names a public address for the
authorization page (`deployment_enabled`). The bot is registered when, besides, it holds
`delegation: consented`, and the answer then lists its redirect URIs. An unread
registration answers not registered, so the bot falls back as for none
([HTTP API](../reference/http-api.md#operations-and-discovery)). The authorization page the link
opens (`/oauth/delegate`) names the bot, its org, the namespaces it asks for with a role
on each, and the expiry: the bot's roles on the namespaces the person reads themself, each
at the lower of the bot's role and the person's, so a namespace the person cannot read is
not named. The consent records each namespace at the role shown, and no token carries a
role above it: each carries the lower of that role and the bot's role at its exchange. An
approval records a row of `loom.delegation_consents` (`server/auth/consent.py`), through
`governed_write`, and sends the browser back to the bot with a single-use code. A consent
is one row per version under its `consent_id`; a revoke writes the revocation of every
token whose parents name the consent before its tombstone version, so no token outlives
it. Writing the tombstone first would let a replica whose revocation list lags mint from
the refresh grant while the consent reads revoked nowhere yet. An approval, a renewal and
a revoke hold the claim of the bot and the person (`grant_claims.consent_change`) from
their read to their write, so a renewal never writes a live version over a tombstone: a
revoked consent comes back no other way, and a new approval gets a new id.

The person lists and revokes their consents (`delegation.list`, `delegation.revoke`), and
an org admin every person's. Both answer a sign-in session of the person, a third-party
client's included, or an org admin, never a token that reads as the person
(`reads_as_creator`), so a bot never lists or revokes the consents of the person it reads
as. Every row is cut to the caller's org-wide view, the person's own included, so a
namespace the caller cannot read is never named; the cut is stated in the listing's
statement, so a consent the view reaches none of is not read at all. A view that cannot
be told, or that a failed read cut (a sharing read that fails leaves only the caller's own
collection), lists nothing: the listing answers 503, never a shorter list. A revoke by
anyone but the consent's person, an org admin whose view reaches it or an admin of a
namespace it names answers as for an unknown id; when a check it needed could not be read
and none passed, that answer counts as the server's failure. The listing's last use is the
newest `auth.delegation_token` audit row of the consent within 30 days, read on the audit
log's key; there is no last-use column, since keeping one would write a version of the
consent at every exchange. That read parses every token row of the org in those 30 days,
so its cost grows with the org's exchanges (about a second of one core for three million
rows); it stops at 150 ms (`consent.LAST_USE_READ_S`), and the listing then answers
`last_use_unread` within its budget. A row cut to the view answers no last use: a token
issued under it can serve a read in a namespace the caller does not see.

An org admin, and a platform admin, reach both from the dashboard's Users → Bots: a bot's
detail lists its consents (`delegation.list` with `scope: "org"` and the bot), read when
the detail first opens, filtered by a person and paged with the listing's cursor, and
**Revoke** sends `delegation.revoke` after a confirmation. The detail shows what the
listing answers: a consent's namespaces cut to the reader's view and no consent that view
reaches none of, with no count of what was left out, as for the bot's roles, mappings and
use beside it.

## Renewal

From `auth_delegation_renew_notice_days` before the consent's end, at most half of
`auth_delegation_max_days` so that a consent just approved or renewed is not due, the
exchange answer and `/v1/whoami` carry a renewal link. It is a consent link with the
consent's id (`rid`) and no PKCE challenge, signed for an audience of its own
(`#delegation-renew`), so the server signs it from what it holds: whoami from the token's
`consent_exp` claim with no read. Its page names the consent's namespaces the person's
view holds; while that view cannot be told, or a failed read cut it, the page answers 503
and the link opens again. Its Approve, by the consent's own person while the consent
is live, writes under the pair's claim a version with the same `consent_id` and namespace
roles and a later `expires_at` (a widening record after the commit), and sends no code. The
bot's refresh grant outlives the consent by `auth_delegation_max_days`, so the next exchange
reads the later end, mints past the old one with the same grant and answers a re-signed
grant for the later end. No request is refused in between. A build that does not know the
renewal audience refuses the link as no link and records nothing.

An exchange whose consent is revoked, expired, missing or another bot's or person's, or
whose grant passed its own expiry while its signature, audience and issuer hold, answers
`invalid_grant` with `reason: delegation_required`. When the exchange sends the bot's PKCE
challenge and a registered return URL, the refusal carries a fresh `consent_link` for the
grant's person; the server never makes up either. A grant that does not verify names no
person and answers plain `invalid_grant`.

## Group consent

An org admin lets a consented bot read as every member of one group, with no page visit by
any of them (`delegation.admin_consent.set`, from Users → Bots → the bot → Group consent). A
group consent is a row of `loom.delegation_consents` of kind `admin_group`, with no person,
the group's id, the admin who set it, the bot's namespaces at its roles when it was set, and
an expiry within `auth_delegation_max_days`. Setting it again for the same bot and group
keeps its id and the admin who created it and takes the new expiry and roles; an org holds
at most 1000 live group consents. A set and a revoke of one (bot, group), the revoke an
erasure makes included, hold its claim (`grant_claims.group_consent_change`), so they never
interleave and a set never brings a revoked consent back; a set holds the bot's claim from
its read of the bot to its write, as an approval does, so no disable lands between them.
The admin sets it in their own name: a token another minted for them, a bot
reading as them, an impersonation or a service account is refused.

The bot exchanges a person assertion instead of a refresh grant: a JWT signed by its own
key, of header `typ` `loom-person+jwt`, that names the person's address as `sub`, made for
the token endpoint, living at most five minutes and spent once. A client assertion is never
taken as one, nor one as a client assertion. The exchange resolves the address in the bot's
org to the person's canonical subject, reads the groups that hold the person as their
group grants read them (`sharing.groups_of`, through the grant cache), and reads every live
group consent of the bot for those groups and the person's opt-out under every spelling of
their subject, in one decision statement. The token's consent is the covering one that ends
last. An unknown address, a person no consent covers and a member who opted out all get
the same `invalid_grant` with `reason: delegation_required`, with a consent link when the
bot sent the fields one needs: the bot cannot probe addresses for membership, and only the
`loom.auth.delegation` outcomes (`person_unknown`, `not_member` and `opted_out`, and,
below, `audience_not_permitted` and `inactive`) tell them apart. The person's own consent
wins: the SDKs exchange a stored refresh grant first, and try a person assertion only with
none and when no audience is asked, since a group consent binds none.

A member opts out of one bot's group consents with `delegation.revoke` on a group consent
that holds them, from their own list of bots that read as them. The opt-out is a row of
kind `opt_out` under an id derived from (org, bot, person), so a second opt-out writes
nothing; it outranks every group consent of the bot, present or later, and lasts until the
person's own data is erased, past a disable of the bot too. Its id is a parent of every
group-consent token issued for the person, so the revocation written before the row ends
those tokens on every replica within the revocation list's refresh, and the row refuses
every exchange after it; a replica that holds the revocation before the row lands refuses
the exchange too, counted `inactive`. There is no op that undoes an opt-out: a member who
wants the bot back approves it on the consent page, which gives a person's consent that
the bot uses first. Only the org admin ends a group consent for everyone
(`delegation.admin_consent.revoke`); an org admin who sends `delegation.revoke` with its
id is told to use that op. A disable of the bot ends its group consents as it ends
people's.

A person's own list shows each group consent that holds them, with whether they opted out,
cut to their view as their own consents are, and the org admin lists the org's live group
consents cut to the admin's view (`delegation.admin_consent.list`). Erasing the admin who
set a group consent ends it, its tokens first; erasing a member deletes their opt-out.

## Public clients

A public client runs on a person's device and holds no key. An org admin registers the
https URL of its client ID metadata document as a bot with `public_client`
([public clients](../operations/sso.md#public-clients)), and the client sends no consent
link: it starts at `/oauth/authorize` with that URL as its `client_id`. Once the person
signs in there, the same page shows what the bot the person's own org registers the URL
to would read as them (`consent.offered`). Approve records exactly that
(`consent.approve_public`), the registration read again under the bot's claim, and sends
the browser back with a single-use code. The code is signed for an audience of its own
(`#delegation-public-code`) and names the client, the redirect URI and the PKCE
challenge. The client redeems it at `/oauth/token` with the PKCE verifier alone
(`consent.redeem_public_code`) for an access token as below, of kind `public_client`
(`ck`), and, in place of a refresh grant, a rotating refresh token once every live process
can find one ([a public client's refresh](#a-public-clients-refresh)). A code whose
signature does not verify is refused without counting in `loom.auth.delegation`, since a
public client proves no key.

## The tokens

A consented bot redeems the code at `/oauth/token` with a proof of its key
(`private_key_jwt`), the PKCE verifier and the redirect URI, all three checked against the
code, which is spent once. The answer is an access token and a refresh grant. With the
refresh grant as `subject_token` and a fresh proof of its key as `actor_token`, the bot
exchanges for the next access token (RFC 8693 token exchange).

The access token:

| Claim                        | Value                                                                                                                     |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `sub`, `creator`             | the person                                                                                                                |
| `reads_as_creator`           | true: mirrored documents are read as the person                                                                           |
| `act`                        | `{"sub": "sa:<bot>"}`, the party that holds the token (RFC 8693)                                                          |
| `delegation_id`              | the consent                                                                                                               |
| `delegation_group`           | under a group consent: the group, which every request checks still holds the person                                       |
| `parents`, `parent_subjects` | the consent, and the bot's subject, so revoking either ends the token; under a group consent also the person's opt-out id |
| `ns_roles`, `ceiling_bound`  | the consent's namespaces, each at the lower of the role it records and the bot's live role                                |
| `ns_working`                 | the bot's working namespaces, each at its live role up to writer, which only the working rule reads (see [Reach](#reach)) |
| `bot_flags`                  | the bot's narrowing flags: `verify_token` serves a read-only bot's token at viewer                                        |
| `exp`                        | `auth_delegation_token_ttl_s` after issue (300 s by default, at most 900), never past the consent                         |
| `consent_exp`                | when the consent ends, which `/v1/whoami` answers as `consent_expires_at`                                                 |
| `aud_principal`              | for a consent that names audiences, the one the token reads for (see [Audiences](#audiences))                             |

The refresh grant and the code are artifacts signed by the keyring for audiences of their
own (`jwt.sign_artifact`): `verify_token` refuses both as bearers, and neither has a row.
The refresh grant names the bot, the person, the org and the consent, and outlives the
consent by `auth_delegation_max_days`, so a renewal of the consent never strands it: the
consent row, read at each exchange, decides whether a token is minted, and a grant past its
own expiry answers `delegation_required`. Each exchange also refuses a bot or person revoked since, a person whose
account is not active or not provisioned, and a bot that no longer reads as people. A read
that decides a redemption or an exchange and cannot be made now, one past its deadline or
shed included, answers 503 `temporarily_unavailable`, the OAuth error a client retries on.

Each redemption and exchange that mints an access token writes the audit row
`auth.delegation_token`, filed under `-` with the bot as its actor. Its subject names the
token's `jti`, the consent (`consent_id`) and the token's lifetime in seconds (`ttl_s`),
and not the person's address.

### A public client's refresh

A public client on a person's device holds no key, so it has no refresh grant to exchange.
Its code (`consent.redeem_public_code`) answers an access token and, once every live
process reads them ([rolling upgrades](#rolling-upgrades-and-rollback)), the first refresh
token of a session of its own, which the token endpoint keeps as a sign-in session's, under
the record type `public_delegation_refresh` of `loom.oauth_state`. The stored grant names
the person, the org, the client's URL and the consent. The grant is saved once the code is
spent, so one that cannot be saved leaves the access token alone, and the client authorizes
again for the next. A refresh (`oauth._refresh_delegation`, `consent.refresh_public`) takes
the refresh token and the client id alone: it mints while that very consent is live, read
strongly, the URL is still registered in the person's org to an active public client, and
the bot and the person stand as at an exchange, and the refresh token rotates. A consent
that expired or was revoked, or a URL the org no longer registers, answers `invalid_grant`
with `reason` `delegation_required`, and the token is retired: the client signs in again,
and the person sees the approval page. A newer consent of the same person continues no
older session. Each access token of the session names it among its `parents`, so a replay
of a spent refresh token or a logout at `/oauth/revoke`, which end the session, revoke them
too. The session is never the token's `sid`: a token with one reads as the person's own
sign-in session.

A public client reads for the person who signed in to it alone: `reach.resolve` refuses a
content read under `user:<another person>` with 403 `AUTH_INSUFFICIENT`, `reason`
`audience_not_permitted`, from the bot's row (`bot_flags.is_public_client`). `/v1/whoami`
names a delegation token's `client_kind` from the same read: `public` for such a bot,
`confidential` for one that holds a key, and 503 when the row cannot be read.

### Why `act` and not `impersonated_by`

A trusted caller acting for a person (`X-Loom-On-Behalf-Of`) sets `impersonated_by`, and
reads mirrored documents as nobody: the person never agreed to that service reading their
documents, and its reach is its own token's. A delegation token is the person's consent,
bounded by the bot's roles, so mirrors read as the person (`reader_identity.reader_subject`
returns the creator) and `impersonated_by` stays empty. The bot is named in `act` instead:
the request ledger records it in `impersonated_by` beside the person as `subject`, and the
bot's name in `bot`, as the request's read receipts do beside the person read for
([who read and for whom](read-receipts.md#who-read-and-for-whom)); the rate limiter keys on
it (each bot's budget is its own, whoever it reads as), and `/v1/whoami` reports `act` and
`delegation_id`. A token delegated from a delegation token keeps `act` and `delegation_id`,
so it is checked the same way, and it never mints a service-account token.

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

A bot's working namespace (one whose `working_for` names the bot and that carries a
default label) is the other exception: the token reaches it at the bot's own role, at most
writer, without the person's grant ([labels](labels.md#a-bots-runs-for-people)). The
exchange writes the bot's live role on each of its working namespaces, at most writer, to
the token's `ns_working` claim, whatever the consent records there, and answers a
retryable 503 when it cannot read what decides them (the label settings, the restricted
set or the repository registry). Only the working rule reads that claim, as its ceiling,
and it reads `working_for` again on every request, so the claim admits nothing where the
rule does not apply: on a build a release behind, once the namespace leaves the rule, and
for a token delegated from this one, which does not carry it. The working namespace's
default label is checked as on any read: each namespace the label names must be in the
consent, within the bot's roles, and read by the person, or the working namespace answers
as missing.

On a restricted namespace the gate also needs the token's own role at the role asked
(`authz._check_restricted`), which for a delegation token is its role map's entry, counted
at `writer` at most (`authz.restricted_own_role`): the most a person's sign-in carries
there unless they are an org or platform admin. So no delegation token administers a
restricted namespace, whatever its consent records. A person's consent records at most
the role their sign-in reaches without an admin's office (`consent.offered`), but one
approved while the namespace was standard keeps its role after the namespace is
restricted, and a group consent records the bot's roles
(`delegation.handle_admin_consent_set`), `admin` where an operator registered the bot at
`admin`. The cap holds for every token with a creator, service-account and personal
tokens too, and the listings that report such a token's role (`authz.delegated_role`,
`grants.pending_for_me`, `namespace.list_mine`) count it the same way. A token an operator
mints in an admin's name (`loom mint-token`) has no creator and keeps its own role there.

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

## Audiences

A consent may name the audiences the bot's answers for the person reach besides them:
groups of the org that have a member, `everyone` or `public`, never another person. A
group with no member is refused at the link, since every read under it is refused. The
bot asks for them in `delegation.consent_link` (`audiences`, at most 8); the link signs
them, the page says in words who may see what the bot reads (a group by its display
name, or as a group with no name when it has none, never by its id), and the approval
stores them in the consent's `audiences` column and its audit row.
A renewal keeps them, as it keeps the namespaces. The person's list in the dashboard names
them in the page's words (`delegation.list` `audience_names`), read beside the last uses.
When the group names cannot be read, the page answers 503, since the person approves what
it says, while the list names each group as one whose name could not be read and still
shows every consent and its Revoke.

A consent that names no audience is the widest: its tokens may read for any audience a
request names. So when a live consent is approved again with its first audience, the
governance journal records a restriction, and the removal of its last one a widening;
between, an added audience widens and a removed one restricts. A new consent records only
what it widens, as every new row does: its audiences narrow no token issued before it.

Every token of such a consent is bound to one of them: its `aud_principal` claim, which
`reach.resolve` makes the audience of every content read and which refuses another one
403 `audience_bound`. A consent of one audience binds it; for one of several, the bot
names it in the `aud_principal` form field of the code redemption or exchange, and the
answer echoes it, as the token's audit row does. A consent of several with no field
answers `invalid_request` with `reason: audience_ambiguous`; a field naming an audience
the consent does not, in any spelling, or any audience for a consent that names none,
answers `invalid_target` with `reason: audience_not_permitted`. A code redeemed with a
refused field stays unspent. A consent that names no audience binds nothing: its tokens
read as the person, and each request may narrow them with an audience of its own. An org
admin's group consent names none, so the person-assertion exchange refuses any
`aud_principal` the same way, before it spends the assertion or reads the person, and
answers every person alike. Nor does a group consent read for a person whose own live
consent to the bot names audiences: its token would read wider than they consented to. The
exchange reads that consent (`consent.binding_consent`) before the person's groups and
answers the same `delegation_required` as for a person no group consent covers, with a
consent link that asks for those audiences; the consent is the bot's own, so the answer
says nothing of the person's membership. The approval of such a consent revokes, before it
spends the link, the person's opt-out id, which every group-consent token issued for them
names among its parents, as an opt-out does: a group token issued before ends on every
replica within the revocation list's refresh (`jwt_revocation_cache_ttl_seconds`, 30 s by
default) rather than at its own expiry. The revocation holds for the longest a delegation
token lives (900 s), the JWT leeway at its cap (300 s), which a replica whose leeway was
raised during a roll verifies within, the time the consent's write may take to land after
it, bounded by the TTL of the bot's claim the revocation is written under (60 s), and the
replicas' clock skew (5 s): 1265 s, about 21 minutes. The write lands within 50 s of that
claim: the approval's work under the claim is cut off 20 s after it takes the claim, and
never later than 24 s into it; the consent's write runs on to 40 s into the claim (the
TTL less two 10 s statement bounds), and a statement sent before then may still commit
for 10 s. The 40 s count from the bot's claim, not from the consent's own claim taken
after it: the write ends at the earliest end of the claims it holds. An exchange that
read before the consent landed may still mint. While a replica's
revocation list holds it, the exchange answers the person `delegation_required`, as for a
person no group consent covers, rather than issue a token that requests refuse until the
revocation lapses: when their own consent ends that soon or is approved again without
audiences, or when the approval does not land (a spend answered 503 that is not sent
again, a link already spent, or a consent write that fails after the spend). It counts
that refusal `audience_not_permitted` while their consent binds audiences, and after it
`inactive` while a group consent still covers them. A replica whose list has not refreshed
may still issue one, which every request refuses once the list holds the revocation. The
bound audience is read from the token, not the consent row, so a consent the person
approves again with other audiences binds the next token; one issued before lives out its
few minutes.

Before a person consents, a bot registered with `delegation: consented` can still read
for them with its own token under the person's audience (`user:<person>`), within the
bot's roles and what the person may read, as any bot does. The reply's coverage then says
`delegation: "absent"`: it says how the read was served, not whether a consent exists, so
a bot that holds no consent for the person can offer the consent link. The audience phase
reads the bot's row for it (`bot_flags.for_subject`, kept per process), never the consent
store; an unreadable row answers 503.

## Every request

`authenticate_token` checks a token that carries `act` in this order, each refusal a 401
`AUTH_INVALID` with its own `reason`:

1. The revocation list (loaded, as for every token) refuses, on every replica within its
   poll, a person SCIM deactivated (the subject) and a disabled or replaced bot (a parent
   subject) with `revoked`; then a revoked consent (the `delegation_id`) with
   `delegation_required`, the person to approve the bot again; then any other revoked
   parent, a public client's ended session among them, with `revoked`. A disable revokes
   the bot and its consents, so its tokens are refused `revoked`.
2. SCIM provisioning (`scim.refuses_auth`) refuses a person the identity provider
   deactivated: `invalid`, its message saying the person is not actively provisioned.
3. `consent.verify`, after the bot flags, refuses every delegation token while
   `auth_delegation_enabled` is off, a bot whose row says it is no longer active
   (`authz.bot_ended`, kept `grant_cache_ttl_seconds` as for acted-for checks) before the
   revocation list has its cutoff, a person whose account is no longer active
   (`delegation.creator_account_active`), and, for a token with `delegation_group`, a
   person the group no longer holds (`sharing.groups_of`, the grant cache a group change
   invalidates on every replica within the watermark poll): `delegation_inactive`.

A read that cannot be made answers 503 `AUTH_UNAVAILABLE`, never the request: the checks
fail closed. The consent row is not read per request, and there is no consents cache:
everything that ends a consent or a person's group-consent tokens, an opt-out and an
approval that binds audiences included, reaches the revocation list first, so a cache would
only add a copy that can be stale. The row is read, strongly, at each exchange, which
happens every few minutes. Group membership is read per request because nothing that
changes it writes the revocation list.

## What a write records

A delegation token whose bot holds writer on a namespace, where the person holds writer
too, writes under the person's subject as a process: the row's `actor` is
`process:<person>` (`provenance.writer_actor`, through `principals.process_caller`), and its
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

A build before the group-consent migration reads every consent row as a person's own and
does not check `delegation_group`, so it would list a group consent, read an opt-out as a
consent, and serve a group-consent token after the person left the group. Until every live
process runs that migration, the newer build writes no group consent or opt-out (503
`rollout_incomplete`) and answers the person-assertion exchange 503 `temporarily_unavailable`
with `Retry-After: 30`, before either assertion is spent, so the bot sends both again. The
older build never meets a group consent during the roll. A rollback past the migration
first ends every group consent, or turns delegation off and waits 15 minutes
([rolling upgrades](rolling-upgrades.md), rule 675).

A build before `357_consent_audiences.sql`, which adds the consent's `audiences` column,
mints every consent's tokens unbound, reading as the person for any audience, and approves
a link that asks for audiences as one that names none. So a consent link that asks for
audiences answers 503 `rollout_incomplete`, and a redemption or exchange that would bind
a token 503 `temporarily_unavailable`, until every live process runs that migration. A
rollback below it turns delegation off first and keeps it off until the older build
serves alone and an hour has passed, the longest a consent link lives
(`auth_delegation_link_ttl_s` is at most 3600 seconds): the newer build signs links that
ask for audiences until the setting is off. Such consents are then revoked before the
setting is turned on again ([rolling upgrades](rolling-upgrades.md), rule 683).

A build before `478_oauth_state_consent.sql` reads refresh grants of the record type
`session_refresh` alone. It would answer a public client's refresh `invalid_grant` before
anything is spent, and its logout and its replay check would find no such grant and end
nothing, leaving the session refreshing on the newer build. So a public client's code
answers no refresh token until every live process runs that migration
(`oauth.PUBLIC_REFRESH_MIGRATION`), and the client authorizes again for each token, as
before. A refresh answers 503 `temporarily_unavailable`, spending nothing, whenever an
older replica serves again, as during a rollback. The older build reports a revoked
consent's token as `revoked` rather than `delegation_required`, and serves a public client
a person audience naming another person, narrowed to that person's reach as for any bot.
`consent_id`, which the newer build writes on these grants alone, defaults to '' and is
read by no older build. A rollback leaves the grants unread: the newer build stops
refreshing them once an older replica serves, no older build refreshes one, each lapses
within 30 days, and the clients sign in again
([rolling upgrades](rolling-upgrades.md), rule 957).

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
- **A refresh grant per member under a group consent.** A grant per member would need a
  row or a signed artifact per person the bot ever served, and would outlive the person's
  membership; the person assertion is spent once, and every exchange reads the membership
  and the opt-out again.
- **Checking membership only at exchange.** A token would then serve a person who left the
  group for up to its lifetime, and nothing that changes a group writes the revocation list;
  the per-request read is the grant cache's, which a group change invalidates.
- **Letting a group token outlive an approval that binds audiences.** It would read for the
  person unbound for up to `auth_delegation_token_ttl_s` after they consented to the bot
  for an audience alone. Their opt-out id is a parent of every such token already, so
  revoking it ends them with no new claim. The cost: while the revocation holds, the
  exchange refuses the person, should their own consent end that soon or the approval not
  land.
- **An op that undoes an opt-out.** It would let anyone who reaches the person's session
  turn the bot back on with no page, and a person's own consent already does it with the
  page that names what the bot reads.
- **Opaque codes and refresh grants with rows.** A row per code and grant needs its own
  erasure, expiry and replica-wide reads. The signed artifacts carry what the exchange needs,
  a code is spent once through the claim store, and the consent row stays the one authority.
  The cost: retiring the signing key that signed a refresh grant ends it, and its person
  approves again through a new link.
