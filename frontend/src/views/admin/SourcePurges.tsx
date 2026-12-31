import { useState } from "react";
import { listAuditLog } from "../../api/auditLog";
import { useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { useAbortableEffect } from "../../lib/hooks";
import { COPIES_PURGED, sourcePurge, type SourcePurge } from "../../lib/sourcePurges";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { Loading, SectionHeading } from "../../components/ui";

// not a setting: the receipts the list reads, newest first
const SHOWN = 50;

/**
 * "Source purges": the receipts of the namespace's source purges, newest first, each
 * written once no live copy of a source was left (a revoked rolling source's purge among
 * them). Shown to a reader of the namespace's audit log, with a namespace picked.
 */
export function SourcePurges() {
  const identity = useIdentity();
  const reason = useOpReason("audit.list", identity.namespace);
  if (reason !== null || !identity.namespace) return null;
  return <PurgeList org={identity.org} namespace={identity.namespace} />;
}

function PurgeList({ org, namespace }: { org: string; namespace: string }) {
  const [rows, setRows] = useState<SourcePurge[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setRows(null);
      listAuditLog({ org, namespace }, { event_type: COPIES_PURGED, limit: SHOWN, signal })
        .then((r) => live() && setRows((r.rows ?? []).map(sourcePurge)))
        .catch((e) => live() && setError(e));
    },
    [org, namespace, reload],
  );

  let body: React.ReactNode;
  if (error)
    body = <ListState kind="error" things="source purges" error={error} onRetry={() => setReload((n) => n + 1)} />;
  else if (rows === null) body = <Loading label="Loading source purges" />;
  else if (rows.length === 0)
    body = <p className="text-sm text-text-muted">No source&apos;s copies were purged here.</p>;
  else
    body = (
      <ul className="space-y-1 text-sm">
        {rows.map((r) => (
          <li key={r.key} className="break-words">
            <span className="font-medium">{r.source}</span>: {r.words} · <ListTime time={r.doneAt} quiet />
          </li>
        ))}
      </ul>
    );
  return (
    <section aria-labelledby="source-purges-heading" className="mt-6 space-y-2">
      <SectionHeading id="source-purges-heading" level={3} label="Source purges" />
      {body}
    </section>
  );
}
