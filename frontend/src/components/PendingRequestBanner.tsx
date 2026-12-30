import { Suspense, useEffect, useState } from "react";
import type { MyNamespaceEntry } from "../api";
import { optionalLazy } from "../lib/optionalLazy";
import { currentMine, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";

// The notice's code loads only once the namespace in use has a request waiting.
const PendingRequestNotice = optionalLazy(
  () => import("./PendingRequestNotice"),
  (m) => m.PendingRequestNotice,
);

/** A notice when the caller's request to join, or for an upgrade on, the namespace in use
 *  waits for an admin. */
export function PendingRequestBanner() {
  const identity = useStore((s) => s.identity);
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const [fallback, setFallback] = useState<{
    request: ReturnType<typeof sharedMine>;
    rows: MyNamespaceEntry[];
    who: typeof whoami;
    org: string;
  } | null>(null);
  const [withdrawn, setWithdrawn] = useState<MyNamespaceEntry | null>(null);
  const org = identity?.org;
  const namespace = identity?.namespace;

  useEffect(() => {
    if (!org || !namespace || mine) {
      setFallback(null);
      return;
    }
    let cancelled = false;
    const request = sharedMine(org);
    request.then(
      (rows) => {
        if (!cancelled && currentMine(org, request)) setFallback({ request, rows, who: whoami, org });
      },
      () => {
        if (!cancelled) setFallback(null);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [org, namespace, mine, whoami]);

  if (!org || !namespace) return null;
  const rows =
    mine ??
    (fallback?.org === org && fallback.who === whoami && currentMine(org, fallback.request) ? fallback.rows : null);
  const entry = rows?.find((r) => r.namespace === namespace);
  if (!entry || entry === withdrawn || !(entry.pending_role || entry.status === "pending")) return null;
  return (
    <Suspense fallback={null}>
      {/* Keyed by namespace: a Dismiss holds until the namespace changes. */}
      <PendingRequestNotice
        key={JSON.stringify([org, namespace, whoami?.subject, entry.pending_since, entry.pending_role ?? entry.role])}
        org={org}
        entry={entry}
        onWithdrawn={() => setWithdrawn(entry)}
      />
    </Suspense>
  );
}
