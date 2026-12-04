import { lazy, Suspense, useEffect, useState } from "react";
import type { MyNamespaceEntry } from "../api";
import { sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";

type NoticeModule = Partial<typeof import("./PendingRequestNotice")>;

/** The notice's lazy module, best-effort: no notice when its chunk cannot load, or when the
 *  stale-chunk reload (lib/staleChunk.ts) takes the failure and the import resolves to
 *  nothing. */
export function loadNotice(load: () => Promise<NoticeModule | undefined>) {
  return load().then(
    (m) => ({ default: m?.PendingRequestNotice ?? (() => null) }),
    () => ({ default: () => null }),
  );
}

// The notice's code loads only once the namespace in use has a request waiting.
const PendingRequestNotice = lazy(() => loadNotice(() => import("./PendingRequestNotice")));

/** A notice when the caller's request to join, or for an upgrade on, the namespace in use
 *  waits for an admin. */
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
