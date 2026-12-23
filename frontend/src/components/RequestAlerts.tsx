import { useId, useRef, useState } from "react";
import { Popover } from "@clickhouse/click-ui/Popover";
import { Title } from "@clickhouse/click-ui/Title";
import { getRequestAlerts, type RequestAlertsResponse, type WhoAmI } from "../api";
import { useAfterPaint } from "../lib/afterPaint";
import { useVisiblePoll } from "../lib/hooks";
import { hasOrgAdminClaim, rolePerRow } from "../lib/role";
import { CountBadge } from "./CountBadge";
import { IconButton } from "./IconButton";
import { PopoverTrigger } from "./ui/Menu";

export function RequestAlerts({ whoami, org }: { whoami: WhoAmI; org: string }) {
  if (
    !whoami.authenticated ||
    !whoami.subject ||
    !org ||
    org !== whoami.org ||
    org === "*" ||
    org === "-" ||
    !hasOrgAdminClaim(whoami) ||
    rolePerRow(whoami) ||
    whoami.is_service_account ||
    whoami.read_scope ||
    whoami.read_user_pinned
  )
    return null;

  // Drop the open popover and all its rows in the same render as an account change.
  return <OwnAlerts key={JSON.stringify([org, whoami.subject, whoami.iat])} org={org} />;
}

function OwnAlerts({ org }: { org: string }) {
  const heading = useId();
  const [result, setResult] = useState<RequestAlertsResponse | null>(null);
  const current = useRef<AbortController | null>(null);

  const refresh = async () => {
    current.current?.abort();
    const ctl = new AbortController();
    current.current = ctl;
    try {
      const data = await getRequestAlerts(org, ctl.signal);
      if (!ctl.signal.aborted) setResult(data.org === org ? data : null);
    } catch {
      // A revoked grant or unreadable scope must clear the previous reading.
      if (!ctl.signal.aborted) setResult(null);
    }
  };
  useAfterPaint(() => {
    void refresh();
    return () => current.current?.abort();
  }, [org]);
  useVisiblePoll(refresh, 300_000);

  if (!result?.alerts.length) return null;
  const count = result.alerts.length;
  const label = `${count}${result.truncated ? "+" : ""} request ${count === 1 ? "alert" : "alerts"} for ${org}`;
  return (
    <Popover>
      <span className="relative inline-flex">
        <PopoverTrigger>
          <IconButton icon="warning" label={label} />
        </PopoverTrigger>
        <CountBadge count={count} state="danger" />
      </span>
      <Popover.Content
        align="end"
        aria-labelledby={heading}
        className="w-[min(400px,92vw)] max-h-[480px] overflow-y-auto"
      >
        <Title type="h2" size="sm" id={heading} className="break-words">
          Request alerts for {org}
        </Title>
        <p className="text-xs text-text-muted mt-1">Last 15 minutes across namespaces you can read</p>
        <ul className="mt-2 divide-y divide-border">
          {result.alerts.map((alert) => (
            <li key={JSON.stringify(alert.alert_namespace)} className="py-2 text-sm">
              <strong className="break-all">
                {alert.alert_namespace === null ? "Organization total" : `Namespace ${alert.alert_namespace}`}
              </strong>
              {alert.failing && (
                <p>
                  {alert.faults} of {alert.requests} requests failed on the server.
                </p>
              )}
              {alert.slow && (
                <p>
                  {alert.over_budget} of {alert.ok} successful requests exceeded their latency budget.
                </p>
              )}
            </li>
          ))}
        </ul>
        {result.truncated && <p className="text-xs text-text-muted">Showing the first {count} alerts.</p>}
      </Popover.Content>
    </Popover>
  );
}
