// The credential inventory's words: how each kind's credential goes, equal sentence for
// sentence to the server's `REMOVAL_BY_KIND` (server/core/sealed_columns.py,
// tests/unit/test_credentials_copy.py), and what each row says of where its value is kept.
import type { CredentialKind, CredentialRoot } from "../api/credentials";

const ROTATED = "Rotated or replaced only, by a platform admin or the operator.";

export const REMOVAL_BY_KIND: Record<CredentialKind, string> = {
  source: "Goes when its source is retired (knowledge.source.remove).",
  push_source: "Goes when its source is retired (knowledge.source.remove).",
  repository: "Goes when its repository is removed (code.repo.remove).",
  live_registration: "Goes when its registration is removed (live.source.remove).",
  query_history_registration: "Goes when its registration is removed (knowledge.query_history.remove).",
  tracker_source:
    "Goes when the tracker source is removed (tracker.source.remove), by an admin of every namespace it feeds; one the deployment's configuration defines, by the operator. A tracker feed's credentials go by the operator who runs the feed.",
  connected_account:
    "Goes when its owner disconnects it (connection.disconnect) or its owner is revoked (SCIM deactivation, /v1/admin/revoke_subject, loom revoke-token --subject).",
  read_service_connection:
    "Goes when its owner disconnects it (knowledge.source.worker_disconnect) or its owner is revoked; a record the operator wrote, by the operator at the worker's credential backend.",
  delegation:
    "Goes when it expires, when the person or an admin revokes it (delegation.revoke), when a platform admin disables the bot (/v1/admin/bots.disable), or when an erasure of the person ends it.",
  bot_key: "Goes when a platform admin disables the bot (/v1/admin/bots.disable) or an operator runs loom bot disable.",
  sign_in_connection:
    "Goes when an org admin deletes the sign-in connection (org.sso.delete with its connection_id, from the API, an SDK or loom call); no dashboard page holds it.",
  signing_key: ROTATED,
  model_provider: ROTATED,
  service_secret: ROTATED,
  audit_key: ROTATED,
  embedding_route:
    "Goes when an org admin clears the org's embedding route (org.set_embedding_endpoint with an empty base_url) or a platform admin clears it (/v1/admin/embedding_endpoint.set), or when the org is deleted.",
};

/** A row whose value Loom does not hold. */
export const REFERENCE_NOTE = "Value, age and rotation are kept in the operator's secret store.";
/** A source's row that names its sync-worker profile adds it. */
export const PROFILE_NOTE = "The profile is replaced in the operator's secret store.";
/** Why a reseal leaves the age as it is. */
export const AGE_NOTE = "Counts from the last rotation; a reseal keeps it.";

export const KIND_LABEL: Record<CredentialKind, string> = {
  source: "Source",
  push_source: "Push source",
  repository: "Repository",
  live_registration: "Live registration",
  query_history_registration: "Query history",
  connected_account: "Connected account",
  read_service_connection: "Read-service connection",
  delegation: "Delegation",
  bot_key: "Bot key",
  tracker_source: "Tracker source",
  sign_in_connection: "Sign-in connection",
  signing_key: "Signing key",
  model_provider: "Model provider",
  service_secret: "Service secret",
  audit_key: "Audit key",
  embedding_route: "Embedding route",
};

/** "Sealed under": the root secret a sealed value opens under, in words. */
export const ROOT_LABEL: Record<CredentialRoot, string> = {
  sealing: "Sealing secret",
  sealing_previous: "Sealing secret (previous; reseal needed)",
  none: "Does not open",
};
