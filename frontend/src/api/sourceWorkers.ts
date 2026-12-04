// The source worker setup client, imported from here rather than through the `api.ts`
// barrel: only the Sources list's worker dialogs call it. Each op answers one `status`,
// which the dialogs word; a thrown ApiError is a refusal of the request itself.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type {
  WorkerApproveResult,
  WorkerEnrollForm,
  WorkerEnrollResult,
  WorkerMode,
  WorkerPreviewResult,
  WorkerProfileCursor,
  WorkerProfilesPage,
  WorkerRegisterResult,
  WorkerSetup,
} from "../lib/sourceWorkers";

type Ns = Pick<Identity, "org" | "namespace">;

/** The preview runs the selection check inline, up to about four minutes for the largest
 *  selection; the op's client bound (`client_timeout_s`) is five. */
export const PREVIEW_CALL_MS = 5 * 60_000;

export function listWorkerProfiles(
  id: Ns,
  after: WorkerProfileCursor | null,
  limit: number,
  opts: RequestOpts = {},
): Promise<WorkerProfilesPage> {
  return post(
    "/v1/knowledge.source.worker_profiles",
    { org: id.org, namespace: id.namespace, limit, ...(after ? { after } : {}) },
    opts.signal,
  );
}

/** An empty `modes` revokes the approval; `expectedGeneration` is the one last read. */
export function approveWorkerProfile(
  id: Ns,
  profile: WorkerProfileCursor,
  change: { modes: WorkerMode[]; team_access: boolean },
  expectedGeneration: string,
): Promise<WorkerApproveResult> {
  return post("/v1/knowledge.source.worker_approve", {
    org: id.org,
    namespace: id.namespace,
    worker_id: profile.worker_id,
    profile_digest: profile.profile_digest,
    modes: change.modes,
    team_access: change.team_access,
    expected_generation: expectedGeneration,
  });
}

export function enrollWorkerAccount(id: Ns, form: WorkerEnrollForm): Promise<WorkerEnrollResult> {
  return post("/v1/knowledge.source.worker_enroll", {
    org: id.org,
    namespace: id.namespace,
    worker_id: form.workerId.trim().toLowerCase(),
    profile_digest: form.profileDigest.trim(),
    connection_id: form.connectionId.trim().toLowerCase(),
    connection_generation: form.connectionGeneration.trim(),
  });
}

/** `signal` cancels the preview; without one it is bounded by `PREVIEW_CALL_MS`, and with
 *  one the bound still applies. */
export function previewWorkerSource(id: Ns, setup: WorkerSetup, opts: RequestOpts = {}): Promise<WorkerPreviewResult> {
  const bound = new AbortController();
  const timer = setTimeout(() => bound.abort(new DOMException("timed out", "TimeoutError")), PREVIEW_CALL_MS);
  const cancel = () => bound.abort(opts.signal?.reason);
  if (opts.signal?.aborted) cancel();
  else opts.signal?.addEventListener("abort", cancel, { once: true });
  return post<WorkerPreviewResult>(
    "/v1/knowledge.source.worker_preview",
    { org: id.org, namespace: id.namespace, ...setup },
    bound.signal,
  ).finally(() => {
    clearTimeout(timer);
    opts.signal?.removeEventListener("abort", cancel);
  });
}

export function registerWorkerSource(
  id: Ns,
  setup: WorkerSetup,
  fingerprint: string,
  evidence: string,
): Promise<WorkerRegisterResult> {
  return post("/v1/knowledge.source.worker_register", {
    org: id.org,
    namespace: id.namespace,
    ...setup,
    fingerprint,
    evidence,
  });
}
