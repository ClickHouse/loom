import { getMemoryById, type MemoryWriteReceipt } from "../api";
import { toast, toastError, type ToastAction } from "../components/Toast";
import { useStore } from "../lib/state";
import { openProposals } from "./openProposals";

/** A restatement can name a key that the server never wrote. Look up the actual
 *  writer by ID, then keep that ID on the drawer in case its key is reused. */
function openSavedMemory(org: string, namespace: string, memoryId: string, label: string): ToastAction {
  return {
    label,
    run: async () => {
      const here = () => useStore.getState().identity?.org === org;
      if (!here()) return;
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
      }
    },
  };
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
      action: openProposals(namespace, key),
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
