import type { ToastAction } from "../components/Toast";
import { useStore } from "../lib/state";

/** The proposal's review, in its namespace, which the page switches to for the visit. */
export function openProposals(namespace: string, key: string): ToastAction {
  return {
    label: "Open proposals",
    run: () => {
      const s = useStore.getState();
      if (s.identity && s.identity.namespace !== namespace) s.setIdentity({ ...s.identity, namespace });
      s.navigate("admin:review_queue", { query: { tab: "proposals", key } });
    },
  };
}
