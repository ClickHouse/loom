import { type ReactNode, useState } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";
import { listCostRollup, type CostGroupDim, type CostRow } from "../../api";
import { useIdentity } from "../../lib/state";
import { useAbortableEffect } from "../../lib/hooks";
import { TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { ScopeBadge } from "../../components/ScopeBadge";

/** The days a spend section sums, today (UTC) included. */
const DAYS = 7;

/** Today's date in UTC, as the summary's days are. */
const utcToday = () => new Date().toISOString().slice(0, 10);

/**
 * One ledger operation's spend across the org over the last 7 days, in UTC: one org-wide
 * `cost.summary` read of `operation`'s rows grouped by `groupBy`, folded by `fold` (given
 * the UTC day the read was sent on) into the rows `table` renders under the org's scope
 * badge. Its loading, error and empty states name `things`.
 */
export function OrgSpend<R>({
  operation,
  groupBy,
  things,
  fold,
  table,
}: {
  operation: string;
  groupBy: CostGroupDim[];
  things: string;
  fold: (rows: CostRow[], today: string) => R[];
  table: (rows: R[]) => ReactNode;
}) {
  const identity = useIdentity();
  const [read, setRead] = useState<{ rows: R[] } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setRead(null);
      setError(null);
      const today = utcToday();
      listCostRollup(
        { org: identity.org, namespace: identity.namespace },
        { orgWide: true, days: DAYS, operation, groupBy, signal },
      )
        .then((r) => {
          if (live()) setRead({ rows: r.rows.length ? fold(r.rows, today) : [] });
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, reload],
  );

  if (error) {
    return <ListState kind="error" things={things} error={error} onRetry={() => setReload((n) => n + 1)} />;
  }
  if (read === null) return <TableSkeleton label={`Loading ${things}`} rows={3} />;
  const scope = <ScopeBadge kind="org" value={identity.org} />;
  if (read.rows.length === 0)
    return (
      <div className="flex flex-wrap items-center gap-2 text-sm text-text-muted">
        {scope}
        <Icon name="check-in-circle" size="sm" color="var(--color-success)" aria-hidden="true" />
        <span>{`No ${things} in the last 7 days.`}</span>
      </div>
    );
  return (
    <div>
      <div className="mb-3">{scope}</div>
      {table(read.rows)}
    </div>
  );
}
