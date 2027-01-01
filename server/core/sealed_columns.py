"""Every stored value `server.core.secrets_at_rest.seal` made, as data: where it is kept,
what credential it is and which scope answers for it.

`loom secrets reseal` walks `STORED` (ClickHouse) and, under the Postgres authority,
`STORED_PG`, sealing each value again under a new root. `credentials.list` reads the
entries a credential lives in (`listed`) and lists each row, never its value, to the admins
of its owning scope and of the namespaces that use it (docs/features/credentials.md).
A tracker feed's token is in neither: it is kept in the team's own record database, which
Loom never reads, and each write of its repository row seals it again
(`server/tracker/app/github_feed.py`, `_put`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

CredentialKind = Literal[
    "source",
    "push_source",
    "repository",
    "live_registration",
    "query_history_registration",
    "connected_account",
    "read_service_connection",
    "delegation",
    "bot_key",
    "tracker_source",
    "sign_in_connection",
    "signing_key",
    "model_provider",
    "service_secret",
    "audit_key",
    "embedding_route",
]
# The scope a credential was created in: a namespace, the org, or the deployment.
OwnerScope = Literal["namespace", "org", "deployment"]
# What a credential that no source, repository or bot uses serves.
Serves = Literal["", "sign_in", "analysis", "model_provider", "token_signing"]


@dataclass(frozen=True, slots=True)
class SealedColumn:
    """One column holding sealed values. Every column name is the registry's own constant;
    none comes from a caller."""

    table: str  # 'loom.<table>'
    column: str
    purpose: str  # the `secrets_at_rest` purpose it was sealed under
    key: tuple[str, ...]  # the columns that name one row, in the table's sort order
    path: tuple[str, ...] = ()  # the JSON path inside the column; () is the column itself
    where: str = ""  # a fixed filter over constants, in the store's SQL
    # A fixed filter naming the rows whose value serves now, which the inventory lists and
    # counts alone; the reseal reads past it, since a value kept for no use is still sealed.
    in_force: str = ""
    kind: CredentialKind | None = None
    owner_scope: OwnerScope = "org"
    namespace: str = ""  # the column of the owning namespace (owner scope `namespace`)
    name: str = ""  # the column naming the holder: a source, repository or registration
    owner: str = ""  # the column naming a subject: the holder's owner, or the row's last writer
    age_from: str = ""  # the column whose time starts the rotation age; "" is the seal time
    verified_from: str = ""  # the column of the holder's last passing check; "" is none
    scope_from: str = ""  # the column of what the credential reaches, a string or an array
    uses_from: str = ""  # the column the credential's users name it by
    serves: Serves = ""  # what it serves when nothing names it
    serves_if: str = ""  # the boolean column that says it serves now; "" is always
    # A removed row (`active` false) keeps no credential: the reseal writes it empty.
    clear_retired: bool = False
    # Under the Postgres authority the rows are a Postgres table of the same name and
    # columns, which the reseal reaches through the registry's own path.
    pg_head: bool = False
    listed: bool = True
    why_unlisted: str = ""  # required when `listed` is false


# Each save of the model configuration writes a row of its own and leaves the last one as
# it was: the one in force is the greatest version among the committed rows
# (`server.insights.domain.provider_setup.committed_configuration`).
_COMMITTED: Final = "state IN ('active', 'environment')"
_COMMITTED_CH: Final = (
    f"{_COMMITTED} AND version = "
    f"(SELECT max(version) FROM loom.provider_configuration FINAL WHERE {_COMMITTED})"
)
_COMMITTED_PG: Final = (
    f"{_COMMITTED} AND version = "
    f"(SELECT max(version) FROM loom.provider_configuration WHERE {_COMMITTED})"
)

# Each table holds its values in a ReplacingMergeTree(version): a row written at a higher
# version replaces the one read. Kid `default` holds the root's own record, which `loom
# signing-key record-root` writes. Under the Postgres authority a table `STORED_PG` lists is
# read there instead.
STORED: Final[tuple[SealedColumn, ...]] = (
    SealedColumn(
        "loom.signing_keys",
        "sealed_key",
        "signing_key",
        ("kid",),
        where="kid != 'default'",
        # A retired key signs nothing more, and its row keeps the sealed value.
        in_force="retired_at IS NULL",
        kind="signing_key",
        owner_scope="deployment",
        serves="token_signing",
    ),
    SealedColumn(
        "loom.code_repos",
        "github_token_enc",
        "code_repos.token",
        ("org", "namespace"),
        kind="repository",
        owner_scope="namespace",
        namespace="namespace",
        name="repo",
        owner="created_by",
        scope_from="repo",
        clear_retired=True,
    ),
    SealedColumn(
        "loom.qa_sources",
        "password_enc",
        "qa_sources.password",
        ("org", "name"),
        kind="tracker_source",
        name="name",
        owner="created_by",
        scope_from="database",
        clear_retired=True,
    ),
    SealedColumn(
        "loom.knowledge_sources",
        "credential_enc",
        "knowledge_sources.credential",
        ("org", "namespace", "name"),
        kind="source",
        owner_scope="namespace",
        namespace="namespace",
        name="name",
        owner="owner_subject",
        scope_from="source_kind",
        pg_head=True,
    ),
    SealedColumn(
        "loom.knowledge_sources",
        "secret_enc",
        "knowledge_sources.secret",
        ("org", "namespace", "name"),
        kind="source",
        owner_scope="namespace",
        namespace="namespace",
        name="name",
        owner="owner_subject",
        scope_from="source_kind",
        pg_head=True,
    ),
    SealedColumn(
        "loom.knowledge_sources",
        "approval_enc",
        "knowledge_crawl.approval",
        ("org", "namespace", "name"),
        listed=False,
        why_unlisted="checked claim metadata of a crawl, never a bearer credential",
    ),
    SealedColumn(
        "loom.knowledge_source_push",
        "secret_enc",
        "knowledge_source_push.secret",
        ("org", "namespace", "source_id"),
        kind="push_source",
        owner_scope="namespace",
        namespace="namespace",
        name="name",
        owner="actor",
        pg_head=True,
    ),
    SealedColumn(
        "loom.query_history_sources",
        "password_enc",
        "query_history_sources.password",
        ("org", "namespace", "name"),
        kind="query_history_registration",
        owner_scope="namespace",
        namespace="namespace",
        name="name",
        owner="actor",
        scope_from="databases",
    ),
    SealedColumn(
        "loom.live_sources",
        "credential_enc",
        "live_sources.credential",
        ("org", "namespace", "source_name"),
        where="deleted = 0",
        kind="live_registration",
        owner_scope="namespace",
        namespace="namespace",
        name="source_name",
        owner="actor",
        verified_from="check_ok_at",
        scope_from="database",
    ),
    SealedColumn(
        "loom.connected_accounts",
        "credential_enc",
        "connected_accounts.credential",
        ("org", "subject", "kind"),
        where="active",
        kind="connected_account",
        owner="subject",
        # A provider refresh reseals the value, which is no rotation: the age counts from
        # the connection or reconnection.
        age_from="connected_at",
        scope_from="scopes",
        uses_from="connection_id",
    ),
    SealedColumn(
        "loom.connected_accounts",
        "account_email_enc",
        "connected_accounts.email",
        ("org", "subject", "kind"),
        listed=False,
        why_unlisted="the account's address, listed with its account's credential",
    ),
    # An org's embedding route's key (`org.set_embedding_endpoint`); a cleared route holds ''.
    SealedColumn(
        "loom.org_embedding_endpoints",
        "key_enc",
        "org_embedding_endpoints.key",
        ("org", "role"),
        kind="embedding_route",
        owner="updated_by",
        scope_from="base_url",
        serves="model_provider",
    ),
    SealedColumn(
        "loom.provider_configuration",
        "envelope",
        "model-provider-configuration",
        ("config_id",),
        in_force=_COMMITTED_CH,
        kind="model_provider",
        owner_scope="deployment",
        serves="model_provider",
    ),
    SealedColumn(
        "loom.provider_configuration",
        "progress",
        "provider-rebuild-views",
        ("config_id",),
        path=("recipe", "views"),
        listed=False,
        why_unlisted="a rebuild's progress, no credential",
    ),
    # The audit key's private half; a blanked past-grace key holds ''.
    SealedColumn(
        "loom.audit_keys",
        "sealed_private",
        "audit_key",
        ("kid",),
        # A retired key keeps its private half through its grace only to co-sign the note
        # of its rotation, so a rotation clears an overdue mark at once.
        in_force="retired_at IS NULL",
        kind="audit_key",
        owner_scope="deployment",
    ),
    SealedColumn(
        "loom.analysis_secrets",
        "sealed",
        "analysis.secrets",
        ("id",),
        kind="service_secret",
        owner_scope="deployment",
        serves="analysis",
    ),
    SealedColumn(
        "loom.knowledge_hold_key",
        "sealed",
        "knowledge.hold_key",
        ("id",),
        listed=False,
        why_unlisted="the deployment key that hashes held spans; a reseal never changes it",
    ),
    SealedColumn(
        "loom.entity_hash_key",
        "sealed",
        "entity.hash_key",
        ("id",),
        listed=False,
        why_unlisted="the deployment key that hashes entity values; a reseal never changes it",
    ),
    SealedColumn(
        "loom.knowledge_held_items",
        "sealed_span",
        "knowledge.held_span",
        ("org", "namespace", "source_uri", "match_hmac"),
        listed=False,
        why_unlisted="a held document span, not a credential",
    ),
    SealedColumn(
        "loom.assistant_service",
        "sealed",
        "assistant.service",
        ("id",),
        listed=False,
        why_unlisted="a retired assistant's provisioning, kept sealed and read by nothing",
    ),
    # A live session's identity-provider refresh token. Sign-in state's sealed copies (a
    # code, a device grant, an approval or link in flight, in Keeper or under the Postgres
    # authority in Postgres) are not rewritten by the reseal, see `in_flight`; a
    # `family:<id>` key holds a session's state, nothing sealed.
    SealedColumn(
        "loom.oauth_state",
        "upstream_refresh",
        "oidc refresh token",
        ("record_type", "id"),
        where="record_type = 'session_refresh' AND expires_at > toUnixTimestamp(now())",
        listed=False,
        why_unlisted="a sign-in session's refresh token, which sign-out or expiry ends",
    ),
)

# Postgres columns holding a sealed value, under the Postgres authority only. `where` is in
# Postgres's SQL.
STORED_PG: Final[tuple[SealedColumn, ...]] = (
    SealedColumn(
        "loom.signing_keys",
        "sealed_key",
        "signing_key",
        ("kid",),
        where="kid <> 'default'",
        # A retired key signs nothing more, and its row keeps the sealed value.
        in_force="retired_at IS NULL",
        kind="signing_key",
        owner_scope="deployment",
        serves="token_signing",
    ),
    SealedColumn(
        "loom.audit_keys",
        "sealed_private",
        "audit_key",
        ("kid",),
        # A retired key keeps its private half through its grace only to co-sign the note
        # of its rotation, so a rotation clears an overdue mark at once.
        in_force="retired_at IS NULL",
        kind="audit_key",
        owner_scope="deployment",
    ),
    SealedColumn(
        "loom.org_oidc_connections",
        "client_secret_sealed",
        "org_oidc_connections.client_secret",
        ("org", "connection_id"),
        kind="sign_in_connection",
        scope_from="issuer",
        serves="sign_in",
        serves_if="enabled",
    ),
    # The repository registry's Postgres head holds the token; its ClickHouse table is the
    # head's mirror, without the column.
    SealedColumn(
        "loom.code_repos",
        "github_token_enc",
        "code_repos.token",
        ("org", "namespace"),
        kind="repository",
        owner_scope="namespace",
        namespace="namespace",
        name="repo",
        owner="created_by",
        scope_from="repo",
    ),
    # An org's embedding route's key (`org.set_embedding_endpoint`); a cleared route holds ''.
    SealedColumn(
        "loom.org_embedding_endpoints",
        "key_enc",
        "org_embedding_endpoints.key",
        ("org", "role"),
        kind="embedding_route",
        owner="updated_by",
        scope_from="base_url",
        serves="model_provider",
    ),
    SealedColumn(
        "loom.provider_configuration",
        "envelope",
        "model-provider-configuration",
        ("config_id",),
        in_force=_COMMITTED_PG,
        kind="model_provider",
        owner_scope="deployment",
        serves="model_provider",
    ),
    SealedColumn(
        "loom.provider_configuration",
        "progress",
        "provider-rebuild-views",
        ("config_id",),
        path=("recipe", "views"),
        listed=False,
        why_unlisted="a rebuild's progress, no credential",
    ),
    # A journal on the document bucket keeps its month keys there instead, which `loom
    # secrets` reseals and checks through the journal store.
    SealedColumn(
        "loom.governance_journal_keys",
        "sealed_key",
        "governance_journal_data_key",
        ("period",),
        listed=False,
        why_unlisted="a month key that seals personal ids in governance journal records",
    ),
)

# The one line every view of the inventory carries about uses, the same bytes for every
# reader and row.
USES_NOTE: Final = (
    "Uses are shown only within your view; a credential shown with no use may be used outside it."
)
# What a contract-mode tracker source's row says of its feed's credentials, which Loom
# never reads: the row names neither the repositories nor which of them hold a token.
FEED_REFERENCE: Final = (
    "if a feed writes this record: one per repository the feed configures, if any (a sealed "
    "token or an application key), kept by the operator who runs the feed, which "
    "`loom tracker-feed documents --source` lists"
)
NO_FEED_RUN: Final = "no feed run recorded"
# What `loom secrets reseal --check`, `--dry-run` and `--check-open` and the doctor's
# `sealing_root` line each say, whatever their outcome: a feed's token is in its team's own
# record database, which neither reads.
FEED_NOT_CHECKED: Final = (
    "Tracker feed credentials are not checked: before removing the previous root, run "
    "`loom tracker-feed sync --repo <repo>` once for every repository "
    "`loom tracker-feed documents --source <source>` lists, for each tracker source a feed writes."
)
# A row whose value Loom does not hold.
REFERENCE_NOTE: Final = "Value, age and rotation are kept in the operator's secret store."
# A source's row that names its sync-worker profile adds it.
PROFILE_NOTE: Final = "The profile is replaced in the operator's secret store."
# How each kind's credential goes: the words of the feature page and of each dashboard row.
REMOVAL_BY_KIND: Final[Mapping[CredentialKind, str]] = {
    "source": "Goes when its source is retired (knowledge.source.remove).",
    "push_source": "Goes when its source is retired (knowledge.source.remove).",
    "repository": "Goes when its repository is removed (code.repo.remove).",
    "live_registration": "Goes when its registration is removed (live.source.remove).",
    "query_history_registration": (
        "Goes when its registration is removed (knowledge.query_history.remove)."
    ),
    "tracker_source": (
        "Goes when the tracker source is removed (tracker.source.remove), by an admin of "
        "every namespace it feeds; one the deployment's configuration defines, by the "
        "operator. A tracker feed's credentials go by the operator who runs the feed."
    ),
    "connected_account": (
        "Goes when its owner disconnects it (connection.disconnect) or its owner is revoked "
        "(SCIM deactivation, /v1/admin/revoke_subject, loom revoke-token --subject)."
    ),
    "read_service_connection": (
        "Goes when its owner disconnects it (knowledge.source.worker_disconnect) or its owner "
        "is revoked; a record the operator wrote, by the operator at the worker's credential "
        "backend."
    ),
    "delegation": (
        "Goes when it expires, when the person or an admin revokes it (delegation.revoke), "
        "when a platform admin disables the bot (/v1/admin/bots.disable), or when an erasure "
        "of the person ends it."
    ),
    "bot_key": (
        "Goes when a platform admin disables the bot (/v1/admin/bots.disable) or an operator "
        "runs loom bot disable."
    ),
    "sign_in_connection": (
        "Goes when an org admin deletes the sign-in connection (org.sso.delete with its "
        "connection_id, from the API, an SDK or loom call); no dashboard page holds it."
    ),
    "signing_key": "Rotated or replaced only, by a platform admin or the operator.",
    "model_provider": "Rotated or replaced only, by a platform admin or the operator.",
    "service_secret": "Rotated or replaced only, by a platform admin or the operator.",
    "audit_key": "Rotated or replaced only, by a platform admin or the operator.",
    "embedding_route": (
        "Goes when an org admin clears the org's embedding route (org.set_embedding_endpoint "
        "with an empty base_url) or a platform admin clears it "
        "(/v1/admin/embedding_endpoint.set), or when the org is deleted."
    ),
}
