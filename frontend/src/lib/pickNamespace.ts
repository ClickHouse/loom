import { markNamespaceSeen } from "../api";
import { forgetShared } from "./sharedReads";
import { savePick, useStore } from "./state";
import { sameAnswer } from "./namespace";

/** Open a namespace from the picker or after copying a skill into it. */
export function pickNamespace(ns: string) {
  const { identity, setIdentity } = useStore.getState();
  if (!identity) return;
  // Picking a namespace takes it up: one not in the caller's sessions is badged until it
  // is picked here once. A namespace a token inherits is its creator's to take up, so a
  // pick marks nothing for it. Read the store now, not this render's copy, so a list
  // read that landed since is kept.
  const { myNamespaces, setMyNamespaces } = useStore.getState();
  const picked = myNamespaces?.find((r) => r.namespace === ns);
  const takesUp = picked?.in_sessions === false && !picked.inherited;
  if (myNamespaces && picked && (picked.is_new || takesUp)) {
    const taken = { ...picked, is_new: false, ...(takesUp ? { in_sessions: true } : {}) };
    setMyNamespaces(
      sameAnswer(
        myNamespaces,
        myNamespaces.map((r) => (r === picked ? taken : r)),
      ),
    );
    markNamespaceSeen(identity.org, ns)
      .then(() => forgetShared(`mine:${identity.org}`))
      // A visit that was not recorded took nothing up: the row this pick wrote says what it
      // said before. A row written since holds a newer answer and stays.
      .catch(() => {
        const now = useStore.getState();
        if (now.myNamespaces?.includes(taken)) {
          now.setMyNamespaces(
            sameAnswer(
              now.myNamespaces,
              now.myNamespaces.map((r) => (r === taken ? picked : r)),
            ),
          );
        }
      });
  }
  // An org namespace no row of the person's names opens as a link through the reach does.
  const { orgNamespaces, addReachedNamespace } = useStore.getState();
  const orgRow = orgNamespaces.find((r) => r.namespace === ns);
  if (orgRow && !picked) addReachedNamespace(orgRow);
  setIdentity({ ...identity, namespace: ns });
  savePick(ns);
}
