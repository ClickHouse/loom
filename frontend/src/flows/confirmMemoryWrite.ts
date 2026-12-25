import { getMemoryById, type MemoryWriteReceipt } from "../api";
import { toast, toastError, type ToastAction } from "../components/Toast";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";

let latestOpen = 0;
let openDrafts = 0;
let draftVersion = 0;

/** Keep earlier notifications usable once the current memory forms close. */
export function holdReceiptNavigation() {
  openDrafts++;
  draftVersion++;
  return () => {
    openDrafts--;
  };
}

function receiptAction(org: string, label: string, open: (current: () => boolean) => void): ToastAction {
  const action: ToastAction = {
    label,
    run: () => {
      const request = ++latestOpen;
      const version = draftVersion;
      const current = () => {
        if (request !== latestOpen || useStore.getState().identity?.org !== org) return false;
        if (!openDrafts && draftVersion === version) return true;
        // Running an action dismisses its notification, so keep a way back.
        toast("Finish editing or close the current dialog, then try again.", "info", { action });
        return false;
      };
      if (current()) return open(current);
    },
  };
  return action;
}

export function openProposals(org: string, namespace: string, key: string): ToastAction {
  return receiptAction(org, "Open proposals", () => {
    const s = useStore.getState();
    if (s.identity && s.identity.namespace !== namespace) s.setIdentity({ ...s.identity, namespace });
    s.navigate("admin:review_queue", { query: { tab: "proposals", key } });
  });
}

/** A restatement can name a key that the server never wrote. Look up the actual
 *  writer by ID, then keep that ID on the drawer in case its key is reused. */
function openSavedMemory(org: string, namespace: string, memoryId: string, label: string): ToastAction {
  return receiptAction(org, label, async (current) => {
    // A slower lookup must never replace a newer selection or close its editor.
    let moved = false;
    const stop = useStore.subscribe((next, prev) => {
      if (
        next.identity !== prev.identity ||
        next.navSeq !== prev.navSeq ||
        next.view !== prev.view ||
        next.inspectedMemoryKey !== prev.inspectedMemoryKey ||
        next.inspectedAgent !== prev.inspectedAgent ||
        next.inspectedOwner !== prev.inspectedOwner ||
        next.inspectedScope !== prev.inspectedScope
      )
        moved = true;
    });
    const here = () => !moved && current();
    try {
      const row = await getMemoryById(org, memoryId, { omit_high_value: true });
      if (!here()) return;
      if (!row.found || !row.memory_key || row.memory_id !== memoryId || row.namespace !== namespace) {
        toast("This memory is no longer available.", "info");
        return;
      }
      useStore.getState().inspect(row.memory_key, {
        namespace,
        memoryId,
        agent: row.agent,
        userId: row.user_id,
        sessionId: row.session_id,
        exact: true,
      });
    } catch (e) {
      if (here()) toastError("Couldn't open the memory", e, { read: true });
    } finally {
      stop();
    }
  });
}

/** Proposals require an unused key. Explain a refusal without exposing request fields. */
export function proposalRefusal(e: unknown, namespace: string, key: string): string {
  if (!(e instanceof ApiError)) return humanizeError(e);
  if (e.code === "KEY_HOLDS_FACT")
    return `${namespace} already has an accepted memory under ${key}. Ask a namespace admin to review a correction. Use a different key for a separate fact.`;
  if (e.code === "PRECONDITION_FAILED")
    return `${key} is already in use in ${namespace}. Check Proposals for a pending decision or use a different key for a separate memory.`;
  if (e.code === "PINNED_CONFLICT")
    return `This proposal conflicts with a pinned memory in ${namespace}. Ask a namespace admin to review the pinned memory before proposing a change.`;
  if (e.code === "LOCKED") {
    const by = typeof e.detail.locked_by === "string" && e.detail.locked_by ? ` by ${e.detail.locked_by}` : "";
    return `${key} is locked in ${namespace}${by}, and a proposal cannot change it. An administrator of ${namespace} can unlock it before you propose again.`;
  }
  return humanizeError(e);
}

export const proposalSent = (namespace: string) =>
  `Proposal sent to ${namespace}. An admin must accept it before it appears in team recall.`;

export function confirmMemoryWrite(
  org: string,
  namespace: string,
  key: string,
  result: MemoryWriteReceipt,
  request: "add" | "propose",
) {
  const notify = (message: string, id: string | undefined, label: string) =>
    toast(message, "info", { durationMs: 10000, action: id ? openSavedMemory(org, namespace, id, label) : undefined });
  // A proposed fact can carry a conflict verdict. Its review still lives under Proposals.
  if (result.status === "proposed") {
    const caution = result.conflict_verdict === "conflict" ? " It may disagree with another memory." : "";
    toast(proposalSent(namespace) + caution, "ok", {
      durationMs: 10000,
      action: openProposals(org, namespace, key),
    });
  } else if (result.status === "duplicate") {
    notify(
      `Saved as a possible duplicate in ${namespace}. An admin can compare the copies in Duplicates.`,
      result.duplicate_of || result.memory_id,
      result.duplicate_of ? "Open original" : "Open memory",
    );
  } else if (result.status === "conflicted") {
    notify(
      `Saved in ${namespace}. This may disagree with another memory. An admin can compare them in Conflicts.`,
      result.memory_id,
      "Open memory",
    );
  } else if (result.conflict_verdict === "merge" || (request === "propose" && !result.status)) {
    notify(
      `${namespace} already has this memory. No new copy or proposal was created.`,
      result.memory_id,
      "Open existing memory",
    );
  } else if (request === "propose") {
    notify(`No proposal was confirmed in ${namespace}. Check the saved memory.`, result.memory_id, "Open memory");
  } else toast("Memory added", "ok");
}
