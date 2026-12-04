import { lazy, Suspense, useEffect, useState } from "react";
import type { MyNamespaceEntry } from "../api";
import { sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";

// The notice's code loads only once the namespace in use has a request waiting, and is
// best-effort: no notice when its chunk cannot load, or when the stale-chunk reload
// (lib/staleChunk.ts) takes the failure and the import resolves to nothing.
const PendingRequestNotice = lazy(() =>
  import("./PendingRequestNotice").then(
    (m) => ({ default: m?.PendingRequestNotice ?? (() => null) }),
    () => ({ default: () => null }),
  ),
);

/** A notice when the caller's request to join, or to rise on, the namespace in use waits for
 *  an admin. */
export function PendingRequestBanner() {
  const identity = useStore((s) => s.identity);
  const [entry, setEntry] = useState<MyNamespaceEntry | null>(null);

  useEffect(() => {
    if (!identity) {
      setEntry(null);
      return;
    }
    let cancelled = false;
    sharedMine(identity.org)
      .then((rows) => {
        if (cancelled) return;
        const here = rows.find((r) => r.namespace === identity.namespace);
        setEntry(here && (here.pending_role || here.status === "pending") ? here : null);
      })
      .catch(() => setEntry(null));
    return () => {
      cancelled = true;
    };
    // A memory write cannot change membership — no memoriesVersion here.
  }, [identity?.org, identity?.namespace]);

  if (!entry || !identity) return null;
  return (
    <Suspense fallback={null}>
      {/* Keyed by namespace: a Dismiss holds until the namespace changes. */}
      <PendingRequestNotice key={entry.namespace} org={identity.org} entry={entry} onWithdrawn={() => setEntry(null)} />
    </Suspense>
  );
}
