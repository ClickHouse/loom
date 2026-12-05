// The header bell's one read of the task inbox plane. Apart from `api/tasks.ts`, which
// re-exports it: a module rides in one chunk, and the bell loads at boot, so the bell
// importing the board's client would put all of it in the boot chunk.
import { post } from "../api";
import type { Caller, InboxCount } from "./tasks";

const UI_AGENT = "loom-ui";

/** A task call's body: the caller's own `(org, namespace)` and the dashboard as the agent. */
export function body(id: Caller, extra: object): Record<string, unknown> {
  return { org: id.org, namespace: id.namespace, agent: UI_AGENT, ...extra };
}

/** Per inbox × status counts for the badge — numbers, never rows. Without
 *  `inbox`, every inbox owned by `namespace`. */
export async function taskCounts(id: Caller, inbox?: string): Promise<InboxCount[]> {
  const out = await post<{ counts: InboxCount[] }>("/v1/task.counts", body(id, inbox ? { inbox } : {}));
  return out.counts || [];
}
