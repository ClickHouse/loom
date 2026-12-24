// credentials.list: every stored credential the caller answers for, cut to its view, with
// each one's age and uses and never its value (docs/features/credentials.md).
import { post } from "../api";
import type { RequestOpts } from "../api";

export type CredentialKind =
  | "source"
  | "push_source"
  | "repository"
  | "live_registration"
  | "query_history_registration"
  | "connected_account"
  | "read_service_connection"
  | "delegation"
  | "bot_key"
  | "tracker_source"
  | "sign_in_connection"
  | "signing_key"
  | "model_provider"
  | "service_secret"
  | "audit_key";

export type HolderKind = "source" | "repository" | "registration" | "query_history_registration" | "tracker_source";

export interface CredentialHolder {
  kind: HolderKind;
  namespace?: string;
  name: string;
}

export interface CredentialUse {
  kind: string;
  namespace: string;
  name: string;
  role: string;
}

export interface WorkerReference {
  worker_subject: string;
  profile_digest: string;
  worker_id: string;
  connection_id: string;
  generation: number;
}

export interface FeedReference {
  reference: string;
  provider: string;
  last_run_at: string | null;
  ok: boolean | null;
  error: string;
  last_run: string;
}

export type CredentialRoot = "sealing" | "sealing_previous" | "jwt" | "jwt_previous" | "none";

export interface CredentialEntry {
  credential_id: string;
  kind: CredentialKind;
  org: string;
  owner_scope: "namespace" | "org" | "deployment";
  namespace: string;
  holder: CredentialHolder | null;
  owner: string;
  held_by: "loom" | "operator_secret_store" | "bot";
  reference: WorkerReference | null;
  feed: FeedReference | null;
  scope: string[];
  proof: string;
  verified_at: string | null;
  sealed_at: string | null;
  age_days: number | null;
  overdue: boolean;
  root: CredentialRoot | null;
  uses: CredentialUse[];
  uses_total: number;
}

export interface CredentialsList {
  credentials: CredentialEntry[];
  next_cursor: string | null;
  max_age_days: number;
  uses_note: string;
  as_of: string;
}

export interface CredentialsQuery {
  scope?: "org" | "deployment";
  kinds?: CredentialKind[];
  holders?: CredentialHolder[];
  overdue_only?: boolean;
  limit?: number;
  cursor?: string | null;
}

/** One page of the caller's credentials in `org`. A field left unset is not sent. The
 * deployment's list is a platform admin's route of its own. */
export function listCredentials(
  org: string,
  query: CredentialsQuery = {},
  opts: RequestOpts = {},
): Promise<CredentialsList> {
  const body: Record<string, unknown> = { org };
  if (query.kinds?.length) body["kinds"] = query.kinds;
  if (query.holders?.length) body["holders"] = query.holders;
  if (query.overdue_only) body["overdue_only"] = true;
  if (query.limit) body["limit"] = query.limit;
  if (query.cursor) body["cursor"] = query.cursor;
  const route = query.scope === "deployment" ? "/v1/admin/credentials.list" : "/v1/credentials.list";
  return post(route, body, opts.signal);
}
