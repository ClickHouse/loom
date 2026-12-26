// The `live.source.*` client of the Live tab under Library → Sources and of Health →
// Sources. Each path is a literal, which the op reach census reads. Add, rotate, check and
// approve run the source's checklist or its golden check on the server, up to 60 s, and an
// applied remove retires its cards inline, so each takes the long-call bound: the 60 s
// default would give up while the server goes on. The body goes straight to `post`, which
// logs nothing; nothing here keeps a credential.
import { longSignal, post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type { TierCheck } from "../lib/environmentTiers";
import { ApiError } from "../lib/errors";
import type { KnowledgeSourceRate } from "../lib/knowledgeSources";

type Ns = Pick<Identity, "org" | "namespace">;

export type LiveEngine = "clickhouse" | "mapped" | "promql" | "postgres";
export type CredentialMode = "service" | "connected" | "obo" | "none";

/** One check a registration ran: the server's fixed sentence, what failed and the statement
 *  that fixes it, which the tab renders as they are. */
export interface LiveCheckItem {
  item: number;
  code: string;
  ok: boolean;
  sentence: string;
  statement?: string;
  operation?: string;
  subject?: string;
}

export interface LiveParam {
  name: string;
  type: string;
  required?: boolean;
  min?: number | null;
  max?: number | null;
  max_length?: number | null;
  values?: string[];
  max_range_s?: number | null;
}

export interface LiveColumn {
  name: string;
  type: string;
}

/** One approved operation of a live source, as `live.query` calls it. */
export interface LiveOperationRow {
  id: string;
  address: string;
  kind: "query" | "get" | "status" | "search";
  title: string;
  description: string;
  tags: string[];
  params: LiveParam[];
  columns: LiveColumn[];
  probe_state: "ok" | "failing" | "unknown";
  probed_at: string | null;
  probe_reason: string;
  /** Whose credential a call is sent with: the operation's own mode, else the source's; a
   *  server a release behind leaves it and `attested` out. */
  credential_mode?: CredentialMode;
  /** A mapped operation sending a POST that the admin attested only reads. */
  attested?: boolean;
}

/** One operation approving a spec adds, changes or removes: the keys that differ, with
 *  their values before and after. */
export interface LiveOpChange {
  id: string;
  change: "added" | "changed" | "removed";
  fields: string[];
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  widens_audience: boolean;
}

export interface LiveHeaderChange {
  fields: string[];
  before: Record<string, unknown>;
  after: Record<string, unknown>;
}

/** Which column of an operation's answer holds each part of a catalogue's records. */
export interface CatalogueColumns {
  key: string;
  names: string[];
  aliases: string[];
  match_keys: Record<string, string>;
  attributes: Record<string, string>;
}

/** One entity catalogue approving a spec adds, changes or removes: an added or removed
 *  one with its whole declaration, a changed one with the fields that differ. */
export interface LiveCatalogueChange {
  operation: string;
  change: "added" | "changed" | "removed";
  fields: string[];
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
}

/** A partition the removal guard holds: a refresh returned fewer of its rows than the keep
 *  ratio of its last accepted count, so its previous records stay current. */
export interface HeldView {
  /** The count the partition is held against: its last accepted count. */
  accepted: number;
  /** The count the refresh returned, which a confirmation accepts. */
  proposed: number;
  first_held_at: string;
  /** Later refreshes whose count agreed with `proposed`. */
  agreeing_runs: number;
}

export interface LiveCataloguePartition {
  name: string;
  rows: number;
  accepted_at: string;
  /** Set while the removal guard holds the partition; a server a release behind leaves it out. */
  held?: HeldView | null;
}

/** An entity catalogue a source's spec declares, with its state. The fields after
 *  `failures` are a namespace admin's, empty for anyone else. */
export interface LiveCatalogueState {
  operation: string;
  entity_kind: string;
  /** awaiting_approval, first_run, fresh, held, stale or removed; a later server may add one. */
  state: string;
  rows: number;
  last_accepted_at: string;
  last_run_at: string;
  failures: number;
  partitions: LiveCataloguePartition[];
  last_error: string;
  /** What failed and what to change, for `last_error`. */
  last_error_text: string;
  /** Counts of what runs kept out, by reason: never a value. */
  dropped: Record<string, number>;
  columns: CatalogueColumns | null;
  partition_column: string;
}

export interface LiveSpecDiff {
  added: string[];
  changed: string[];
  removed: string[];
  changes: LiveOpChange[];
  header: LiveHeaderChange | null;
  /** A server a release behind leaves it out. */
  catalogue_changes?: LiveCatalogueChange[];
}

/** The spec a source waits to approve, as a namespace admin's row shows it. */
export interface LivePendingSpec {
  digest: string;
  diff: LiveSpecDiff;
  /** Hosts approving it lets the org's live calls reach that the allowlist does not list. */
  hosts_added: string[];
  set_by: string;
  set_at: string | null;
}

export interface LiveSetSpecAnswer {
  name: string;
  digest: string;
  state: "pending" | "unchanged";
  added: string[];
  changed: string[];
  removed: string[];
  changes: LiveOpChange[];
  header: LiveHeaderChange | null;
  catalogue_changes?: LiveCatalogueChange[];
  hosts_added: string[];
}

export interface LiveRemoveAnswer {
  removed: boolean;
  dry_run: boolean;
  name: string;
  operations: number;
  cards_retired: number;
  cards_kept: number;
  /** The server's sentence of what was, or would be, removed. */
  summary: string;
}

export interface LiveLimits {
  estimate_max_rows: number;
  max_execution_s: number;
  max_range_s: number;
  min_step_s: number;
  max_points_per_series: number;
  max_series: number;
  max_in_flight: number;
  permission_lag_s: number;
}

/** One label matcher a PromQL source adds to every selector of every query. */
export interface LiveMatcher {
  label: string;
  op: "=" | "!=" | "=~" | "!~";
  value: string;
}

/** A PromQL source's options: where its query API is served, how Loom signs in, the
 *  tenant header it sends and the matchers it enforces. */
export interface PromqlOptions {
  path_prefix: string;
  auth: "bearer" | "basic" | "none";
  tenant_header: string;
  tenant_value: string;
  enforced_matchers: LiveMatcher[];
}

/** A namespace's live source. The fields after `ad_hoc_sql` are a namespace admin's, null for
 *  anyone else; a server a release behind leaves the health fields and `pending` out. */
export interface LiveSourceRow {
  name: string;
  source_id: string;
  engine: string;
  credential_mode: string;
  generation: number;
  check_state: "pending" | "ready" | "refused";
  serving: "ready" | "pending" | "refused" | "stale";
  checked_at: string | null;
  check_ok_at: string | null;
  check_expires_at: string | null;
  objects: string[];
  cluster_reads: boolean;
  active_spec: string;
  pending_spec: string;
  operations: LiveOperationRow[];
  /** The source's environment tier as stored; left out when it has none. */
  tier?: string | null;
  /** Its tier against the deployment's, the override's reason a namespace admin's alone;
   *  left out for a source with no tier on a deployment with none, and by a server a
   *  release behind. A `mismatch` serves no call. */
  tier_check?: TierCheck | null;
  ad_hoc_sql: boolean;
  checks?: LiveCheckItem[] | null;
  host?: string | null;
  login?: string | null;
  port?: number | null;
  secure?: boolean | null;
  database?: string | null;
  replica_hosts?: string[] | null;
  limits?: LiveLimits | null;
  attested_objects?: string[] | null;
  value_columns?: string[] | null;
  required_filters?: Record<string, string> | null;
  hop_grant_public_key?: string | null;
  hop_grant_issuer?: string | null;
  promql?: PromqlOptions | null;
  worker_id?: string | null;
  profile_digest?: string | null;
  account_profile_digest?: string | null;
  placement_values?: string[] | null;
  ad_hoc_sql_stored?: boolean | null;
  ad_hoc_sql_off?: "deployment" | "role" | null;
  pending?: LivePendingSpec | null;
  breaker?: "closed" | "open" | "half_open" | null;
  opened_at?: string | null;
  outcomes_24h?: Record<string, number> | null;
  org_cap?: number | null;
  rate?: KnowledgeSourceRate | null;
  /** The entity catalogues the spec declares; a server a release behind leaves it out. */
  catalogues?: LiveCatalogueState[];
  audience?: string;
}

/** What `live.source.add` takes: a first add, or a re-add that sends only what changed,
 *  whose unsent fields keep their stored values. A null port or database takes the
 *  engine's default. */
export interface LiveSourceAddBody extends Ns {
  name: string;
  engine?: LiveEngine;
  credential_mode?: CredentialMode;
  host?: string;
  port?: number | null;
  secure?: boolean;
  database?: string | null;
  login?: string;
  credential?: string;
  objects?: string[];
  replica_hosts?: string[];
  cluster_reads?: boolean;
  limits?: Partial<LiveLimits>;
  attested_objects?: string[];
  value_columns?: string[];
  required_filters?: Record<string, string>;
  ad_hoc_sql?: boolean;
  promql?: PromqlOptions;
  /** A mapped source's: the source worker, the live profile it runs and, for operations
   *  that read as a person, the account profile, by digest; and the placement values whose
   *  rows it returns. */
  worker_id?: string;
  profile_digest?: string;
  account_profile_digest?: string | null;
  placement_values?: string[];
  /** The source's environment tier, "" for the deployment's; unsent keeps the stored one. */
  tier?: string;
  /** A namespace admin's reason a source of another tier than the deployment's belongs
   *  here; read only when the tiers differ. */
  tier_override_reason?: string;
}

export interface LiveSourceRotateBody extends Ns {
  name: string;
  credential: string;
  login?: string;
}

/** The most live sources one `live.source.list` call answers. */
export const LIVE_SOURCES_MAX = 1000;

/** A list row read with `fields` F: those columns, and the name and id every row has. */
export type LiveSourceColumns<F extends keyof LiveSourceRow> = Pick<LiveSourceRow, F | "name" | "source_id">;

/** A namespace's live sources, the first `LIVE_SOURCES_MAX`; with `fields`, only those
 *  columns, and the server skips the reads of the columns left out. During a rolling
 *  upgrade, a replica on a build that does not serve a named column refuses the name with
 *  a 422: the list is read again with every column, which that build answers without it. */
export async function listLiveSources<F extends keyof LiveSourceRow = keyof LiveSourceRow>(
  id: Ns,
  opts: RequestOpts & { fields?: readonly F[] } = {},
): Promise<{ sources: LiveSourceColumns<F>[] }> {
  const body = { org: id.org, namespace: id.namespace, limit: LIVE_SOURCES_MAX };
  if (!opts.fields) return post("/v1/live.source.list", body, opts.signal);
  try {
    return await post("/v1/live.source.list", { ...body, fields: opts.fields }, opts.signal);
  } catch (e) {
    if (!(e instanceof ApiError && e.status === 422 && Array.isArray(e.detail.unknown_fields))) throw e;
    return post("/v1/live.source.list", body, opts.signal);
  }
}

/** What an add answers: the source's row, and the request fields a server a release behind
 *  did not know, which it stored the source without. */
export interface LiveSourceAddAnswer extends LiveSourceRow {
  ignored_args?: string[] | null;
}

export function addLiveSource(body: LiveSourceAddBody, opts: RequestOpts = {}): Promise<LiveSourceAddAnswer> {
  return post("/v1/live.source.add", body, longSignal(opts.signal));
}

export function rotateLiveSource(body: LiveSourceRotateBody, opts: RequestOpts = {}): Promise<LiveSourceRow> {
  return post("/v1/live.source.rotate", body, longSignal(opts.signal));
}

export function checkLiveSource(id: Ns, name: string, opts: RequestOpts = {}): Promise<LiveSourceRow> {
  return post("/v1/live.source.check", { org: id.org, namespace: id.namespace, name }, longSignal(opts.signal));
}

/** Set a source's spec; `attestReadPosts` names a mapped spec's POST operations the admin
 *  attests only read, sent only when it names one. */
export function setLiveSpec(
  id: Ns,
  name: string,
  spec: Record<string, unknown>,
  opts: RequestOpts & { attestReadPosts?: readonly string[] } = {},
): Promise<LiveSetSpecAnswer> {
  const body = { org: id.org, namespace: id.namespace, name, spec };
  const attested = opts.attestReadPosts ?? [];
  return post(
    "/v1/live.source.set_spec",
    attested.length ? { ...body, attest_read_posts: [...attested] } : body,
    opts.signal,
  );
}

/** Approve the pending spec by the whole digest the person was shown. */
export function approveLiveSpec(id: Ns, name: string, digest: string, opts: RequestOpts = {}): Promise<LiveSourceRow> {
  return post(
    "/v1/live.source.approve",
    { org: id.org, namespace: id.namespace, name, digest },
    longSignal(opts.signal),
  );
}

/** Without `apply`, what would be removed; with it, the removal. */
export function removeLiveSource(
  id: Ns,
  name: string,
  apply: boolean,
  opts: RequestOpts = {},
): Promise<LiveRemoveAnswer> {
  const body = { org: id.org, namespace: id.namespace, name, apply };
  return post("/v1/live.source.remove", body, apply ? longSignal(opts.signal) : opts.signal);
}

/** What confirming a held catalogue partition accepts, or accepted. */
export interface LiveCatalogueConfirmAnswer {
  source_name: string;
  operation: string;
  partition: string;
  /** The partition's last accepted count, before the confirmation. */
  accepted_rows: number;
  /** The held count the confirmation accepts. */
  proposed_rows: number;
  /** An estimate of the partition's records the next refresh retires, other partitions' not counted. */
  would_retire: number;
  preview_sha256: string;
  /** False for the dry run, which changed nothing. */
  confirmed: boolean;
  refresh_requested: boolean;
}

/** Without `previewSha256`, the dry run of confirming a held catalogue partition; with the
 *  hash that dry run answered, the confirmation. */
export function confirmLiveCatalogue(
  id: Ns,
  sourceName: string,
  operation: string,
  partition: string,
  previewSha256 = "",
  opts: RequestOpts = {},
): Promise<LiveCatalogueConfirmAnswer> {
  const body = { org: id.org, namespace: id.namespace, source_name: sourceName, operation, partition };
  return post(
    "/v1/live.catalogue.confirm",
    previewSha256 ? { ...body, preview_sha256: previewSha256 } : body,
    opts.signal,
  );
}
