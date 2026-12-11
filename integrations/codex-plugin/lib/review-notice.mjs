// The human-facing SessionStart notice is separate from the primer injected into
// the agent's context. Keep the workload terminology row-based: conflicts.list
// counts conflicted memory rows, not independent pairs.

export const REVIEW_NOTICE_INTERVAL_MS = 24 * 60 * 60 * 1000;

export function reviewNotice({ count, serverUrl, namespace, previous, now = Date.now() }) {
  const rows = Number(count);
  if (!Number.isSafeInteger(rows) || rows <= 0 || !namespace) return null;

  const priorRows = Number(previous?.count);
  const priorAt = Number(previous?.notified_at);
  if (priorRows === rows && Number.isFinite(priorAt) && priorAt <= now && now - priorAt < REVIEW_NOTICE_INTERVAL_MS) {
    return null;
  }

  let reviewUrl;
  try {
    reviewUrl = new URL("/admin/review_queue", serverUrl);
    reviewUrl.searchParams.set("namespace", namespace);
  } catch {
    return null;
  }

  return {
    message:
      `Loom memory review needed: ${rows.toLocaleString()} conflicted rows need attention. ` +
      `Review the namespace queue: ${reviewUrl.toString()}`,
    state: { count: rows, notified_at: now },
  };
}
