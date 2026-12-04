// Source worker setup: the wire shapes of the five worker setup ops
// (`server/knowledge/api/models_worker_setup.py`) and the words the dashboard shows for
// each answer. Pure: no request is made here.

export type WorkerMode = "live" | "snapshot" | "selected_refresh";

export const WORKER_MODES: readonly WorkerMode[] = ["live", "snapshot", "selected_refresh"];

export interface WorkerProfileCursor {
  worker_id: string;
  profile_digest: string;
}

export interface WorkerProfile {
  worker_id: string;
  profile_digest: string;
  provisioned_modes: WorkerMode[];
  approved_modes: WorkerMode[];
  provisioned_team_access: boolean;
  approved_team_access: boolean;
  enrollment_configured: boolean;
  approval_active: boolean;
  /** Exact decimal text: a Postgres bigint a JSON number cannot carry. */
  approval_generation: string;
}

export interface WorkerProfilesPage {
  status: "ok" | "denied" | "unavailable";
  profiles?: WorkerProfile[];
  next_page?: WorkerProfileCursor | null;
}

export interface WorkerApproveResult {
  status: "ok" | "denied" | "stale" | "unavailable";
  approval_generation?: string | null;
}

export interface WorkerEnrollResult {
  status: "ok" | "denied" | "overloaded" | "timeout" | "unavailable";
  connection_id?: string | null;
  connection_generation?: string | null;
}

export interface WorkerSetup {
  name: string;
  worker_id: string;
  profile_digest: string;
  connection_id: string;
  mode: WorkerMode;
  team_access: boolean;
  selection: { type: "resource"; id: string }[];
}

export type WorkerPreviewStatus = "ok" | "denied" | "name_taken" | "overloaded" | "timeout" | "unavailable";

export interface WorkerPreviewResult {
  status: WorkerPreviewStatus;
  reader_policy?: "owner_only" | "current_team_access" | null;
  stores_copy?: boolean | null;
  disclosure?: string | null;
  selected?: number | null;
  fingerprint?: string | null;
  evidence?: string | null;
  /** Unix seconds. */
  expires_at?: number | null;
}

export type WorkerRegisterStatus = "ok" | "denied" | "name_taken" | "stale" | "overloaded" | "unavailable";

export interface WorkerRegisterResult {
  status: WorkerRegisterStatus;
  source_id?: string | null;
  name?: string | null;
}

/** What a preview proved, and what Confirm sends back with it. */
export interface WorkerPreviewEvidence {
  setup: WorkerSetup;
  fingerprint: string;
  evidence: string;
  expiresAt: number;
}

/** The server's bounds (`MAX_SETUP_RESOURCES`, `MAX_WORKER_PROFILE_PAGE`, `SOURCE_NAME_RE`). */
export const MAX_SELECTION = 240;
export const PROFILE_PAGE = 50;
const SOURCE_NAME = /^[a-z][a-z0-9_-]{1,31}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DIGEST = /^[0-9a-f]{64}$/;
const GENERATION = /^[1-9][0-9]{0,18}$/;
// The account and approval tables' bigint; 19 digits reach past it.
const MAX_GENERATION = 2n ** 63n - 1n;

/** A positive generation the server accepts: exact decimal text up to 2**63 - 1. */
export function validGeneration(text: string): boolean {
  return GENERATION.test(text) && BigInt(text) <= MAX_GENERATION;
}
const MAX_ID_BYTES = 2048;
// Every C0 and C1 control, the characters the server refuses in an identity.
// biome-ignore lint/suspicious/noControlCharactersInRegex: the server's own rule, matched here.
const CONTROL = /[\u0000-\u001f\u007f-\u009f]/;

export const MODE_LABEL: Record<WorkerMode, string> = {
  live: "Live",
  snapshot: "Snapshot",
  selected_refresh: "Selected refresh",
};

export const MODE_HINT: Record<WorkerMode, string> = {
  live: "Reads a resource when someone asks and keeps no copy.",
  snapshot: "Keeps a copy of each resource, read once.",
  selected_refresh: "Keeps a copy of each resource and reads it again on a schedule.",
};

/** How often what the source returns is brought up to date, by mode. */
export const MODE_REFRESH: Record<WorkerMode, string> = {
  live: "No refresh needed: each read fetches the resource as it is now.",
  snapshot: "Not refreshed: the copy stays as first read.",
  selected_refresh: "Refreshed on a schedule.",
};

/** The modes a collection may approve or use: those the operator provisions, in order. */
export function modesIn(modes: readonly WorkerMode[]): WorkerMode[] {
  return WORKER_MODES.filter((m) => modes.includes(m));
}

/** A profile's approved modes that the operator still provides, in order. */
export function servedModes(profile: WorkerProfile): WorkerMode[] {
  return modesIn(profile.approved_modes.filter((m) => profile.provisioned_modes.includes(m)));
}

/** The one mode a worker source registers with: the setup contract
 *  (`WorkerSourceSetup`) answers `unavailable` for `snapshot`, `selected_refresh` and team
 *  reads, so the add form offers neither; approving them stays in Worker profiles. */
export const REGISTERED_MODE: WorkerMode = "live";

/** A profile a member can add a source on: an active approval that still serves `live`. */
export function usableProfile(p: WorkerProfile): boolean {
  return p.approval_active && servedModes(p).includes(REGISTERED_MODE);
}

/** An opaque id cut to its start, for a row's label; the full id is in its tooltip. */
export function shortId(id: string, length = 12): string {
  return id.length > length ? `${id.slice(0, length)}…` : id;
}

export function profileKey(p: Pick<WorkerProfile, "worker_id" | "profile_digest">): string {
  return `${p.worker_id}/${p.profile_digest}`;
}

/** One approval's state, in words. */
export function approvalLine(p: WorkerProfile): string {
  if (!p.approval_active) return "Not approved";
  if (p.provisioned_modes.length === 0) return "Approved, but the operator no longer provides this profile";
  const modes = servedModes(p);
  if (modes.length === 0) return "Approved, but the operator no longer allows any approved mode";
  const team = p.approved_team_access ? ", team reads" : "";
  return `Approved: ${modes.map((m) => MODE_LABEL[m]).join(", ")}${team}`;
}

/** The approve body's change: modes in order, and team access only with a mode. */
export function approvalChange(
  modes: readonly WorkerMode[],
  teamAccess: boolean,
): { modes: WorkerMode[]; team_access: boolean } {
  const ordered = modesIn(modes);
  return { modes: ordered, team_access: ordered.length > 0 && teamAccess };
}

/** The profile as an `ok` approval leaves it: the change sent and the new generation. */
export function approvedProfile(
  p: WorkerProfile,
  change: { modes: WorkerMode[]; team_access: boolean },
  generation: string,
): WorkerProfile {
  return {
    ...p,
    approved_modes: change.modes,
    approved_team_access: change.team_access,
    approval_active: change.modes.length > 0,
    approval_generation: generation,
  };
}

export function approvalChanged(p: WorkerProfile, modes: readonly WorkerMode[], teamAccess: boolean): boolean {
  const next = approvalChange(modes, teamAccess);
  const now = approvalChange(p.approval_active ? p.approved_modes : [], p.approved_team_access);
  return next.modes.join() !== now.modes.join() || next.team_access !== now.team_access;
}

/** Every `denied` ends with this: the server serves worker setup only to a client whose
 *  transport declares session protection, so a refusal may mean only that. */
export const PROTECTED_ONLY = "Loom serves source worker setup only to a client that declares session protection.";

export const PROFILES_WORDS: Record<Exclude<WorkerProfilesPage["status"], "ok">, string> = {
  denied: `You can't set up source workers for this collection. ${PROTECTED_ONLY}`,
  unavailable: "This deployment provides no source workers.",
};

export const APPROVE_WORDS: Record<Exclude<WorkerApproveResult["status"], "ok">, string> = {
  stale: "Changed since it was loaded: reload the profiles, then try again.",
  denied: `This change isn't allowed: the operator may not allow that mode or team reads here, or your sign-in can't change approvals. ${PROTECTED_ONLY}`,
  unavailable: "This deployment provides no source workers.",
};

export const ENROLL_WORDS: Record<Exclude<WorkerEnrollResult["status"], "ok">, string> = {
  denied: `This account can't be linked here. Check the account details your operator gave you. ${PROTECTED_ONLY}`,
  overloaded: "Linking is busy right now: try again in a moment.",
  timeout: "The worker didn't answer in time: try again.",
  unavailable:
    "This collection can't link accounts on that profile now: it may not be approved, or the worker can't link accounts.",
};

export const PREVIEW_WORDS: Record<Exclude<WorkerPreviewStatus, "ok">, string> = {
  denied: `You can't add this source here, your account isn't linked in this collection, or it can't read every resource listed. ${PROTECTED_ONLY}`,
  name_taken: "A source already has this name: choose another.",
  overloaded: "Another check on this worker is running, or the worker is at capacity: try again shortly.",
  timeout: "The check ran out of time: try again, or list fewer resources.",
  unavailable: "This source can't be set up now: the deployment, the approval, the mode or team reads can't serve it.",
};

export const REGISTER_WORDS: Record<Exclude<WorkerRegisterStatus, "ok">, string> = {
  denied: PREVIEW_WORDS.denied,
  name_taken: PREVIEW_WORDS.name_taken,
  stale: "The preview no longer holds or has expired: preview again.",
  overloaded: "Another change to this collection's sources is running: try again.",
  unavailable: PREVIEW_WORDS.unavailable,
};

export const READER_WORDS: Record<NonNullable<WorkerPreviewResult["reader_policy"]>, string> = {
  owner_only: "Only you, through your own account.",
  current_team_access: "Members of the collection, each through their own linked account.",
};

/** The selection a text area holds: one exact resource id per line, blank lines skipped.
 *  An id is kept as typed (the server matches it byte for byte), but a line's `\r`. */
export function parseSelection(text: string): string[] {
  return text
    .split("\n")
    .map((line) => (line.endsWith("\r") ? line.slice(0, -1) : line))
    .filter((line) => line.trim() !== "");
}

const encoder = new TextEncoder();

export function selectionProblems(ids: readonly string[]): string[] {
  const out: string[] = [];
  if (ids.length === 0) out.push("List at least one resource id.");
  if (ids.length > MAX_SELECTION) out.push(`List at most ${MAX_SELECTION} resources.`);
  if (new Set(ids).size !== ids.length) out.push("Each resource id may be listed once.");
  if (ids.some((id) => CONTROL.test(id))) out.push("A resource id can't hold a tab or another control character.");
  if (ids.some((id) => encoder.encode(id).length > MAX_ID_BYTES))
    out.push(`A resource id can be at most ${MAX_ID_BYTES} bytes.`);
  return out;
}

export interface WorkerSourceForm {
  name: string;
  workerId: string;
  profileDigest: string;
  connectionId: string;
  selection: string;
}

export function emptyWorkerSourceForm(seed: Partial<WorkerSourceForm> = {}): WorkerSourceForm {
  return {
    name: "",
    workerId: "",
    profileDigest: "",
    connectionId: "",
    selection: "",
    ...seed,
  };
}

export function workerIdProblems(workerId: string, digest: string): string[] {
  const out: string[] = [];
  if (!UUID.test(workerId.trim())) out.push("Enter the worker id your operator gave you.");
  if (!DIGEST.test(digest.trim())) out.push("Enter the profile digest: 64 lower-case hex characters.");
  return out;
}

export function workerSourceProblems(form: WorkerSourceForm): string[] {
  const out: string[] = [];
  if (!SOURCE_NAME.test(form.name.trim()))
    out.push("Name: 2 to 32 lower-case letters, digits, - or _, starting with a letter.");
  out.push(...workerIdProblems(form.workerId, form.profileDigest));
  if (!UUID.test(form.connectionId.trim())) out.push("Enter your linked account's id.");
  out.push(...selectionProblems(parseSelection(form.selection)));
  return out;
}

export function workerSetup(form: WorkerSourceForm): WorkerSetup {
  return {
    name: form.name.trim(),
    worker_id: form.workerId.trim().toLowerCase(),
    profile_digest: form.profileDigest.trim(),
    connection_id: form.connectionId.trim().toLowerCase(),
    mode: REGISTERED_MODE,
    team_access: false,
    selection: parseSelection(form.selection).map((id) => ({ type: "resource", id })),
  };
}

export interface WorkerEnrollForm {
  workerId: string;
  profileDigest: string;
  connectionId: string;
  connectionGeneration: string;
}

export function enrollProblems(form: WorkerEnrollForm): string[] {
  const out = workerIdProblems(form.workerId, form.profileDigest);
  if (!UUID.test(form.connectionId.trim())) out.push("Enter the account id your operator gave you.");
  if (!validGeneration(form.connectionGeneration.trim()))
    out.push("Enter the account generation your operator gave you: a whole number from 1.");
  return out;
}

/** The evidence of an `ok` preview, or null when the answer lacks any part of it. */
export function previewEvidence(setup: WorkerSetup, r: WorkerPreviewResult): WorkerPreviewEvidence | null {
  if (r.status !== "ok" || !r.fingerprint || !r.evidence || typeof r.expires_at !== "number") return null;
  return { setup, fingerprint: r.fingerprint, evidence: r.evidence, expiresAt: r.expires_at };
}

export function evidenceExpired(e: Pick<WorkerPreviewEvidence, "expiresAt">, nowMs: number): boolean {
  return nowMs >= e.expiresAt * 1000;
}
