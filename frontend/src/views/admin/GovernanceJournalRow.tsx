import { useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { getOpsHealth, type OpsHealthCheck } from "../../api";
import { errorRequestId } from "../../lib/errors";
import { useAbortableEffect } from "../../lib/hooks";
import { useStore } from "../../lib/state";

const BADGE: Record<OpsHealthCheck["status"], { state: BadgeState; text: string }> = {
  ok: { state: "success", text: "Journal healthy" },
  warn: { state: "warning", text: "Recovery target not met" },
  fail: { state: "danger", text: "Journal failing" },
};

/** The `governance_journal` check's data keys the row lists, with how each reads. */
const FIELDS: { key: string; label: string; seconds?: boolean }[] = [
  { key: "store", label: "Store" },
  { key: "failure_domain", label: "Failure domain" },
  { key: "genesis_appended_at", label: "Genesis" },
  { key: "coverage_start", label: "Coverage start" },
  { key: "first_covered_point", label: "First covered restore point" },
  { key: "oldest_undrained_seconds", label: "Oldest undrained row", seconds: true },
  { key: "lag_seconds", label: "Lag", seconds: true },
];

function shown(value: unknown, seconds: boolean | undefined): string {
  if (value === null || value === undefined || value === "") return "none";
  return seconds ? `${String(value)} s` : String(value);
}

/**
 * Health → Workers' governance journal row: the `governance_journal` check `ops.health`
 * answers a platform admin, its state, its sentence and its repair, and the store, failure
 * domain, genesis, coverage and drain it reports. An answer without the check (a server a
 * release behind) shows nothing.
 */
export function GovernanceJournalRow() {
  const identity = useStore((s) => s.identity);
  const [check, setCheck] = useState<OpsHealthCheck | null>(null);
  const [error, setError] = useState<unknown>(null);
  useAbortableEffect(
    (signal, live) => {
      if (!identity) return;
      setError(null);
      getOpsHealth({ org: identity.org, namespace: identity.namespace }, { signal })
        .then((r) => {
          if (live()) setCheck(r.checks?.find((c) => c.name === "governance_journal") ?? null);
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity?.org, identity?.namespace],
  );
  if (error) {
    const id = errorRequestId(error);
    return (
      <p className="m-0 mb-3 text-sm text-warn" role="status">
        Journal status could not be read.
        {id && <span className="ml-1 font-mono">{`Request id ${id}.`}</span>}
      </p>
    );
  }
  if (!check) return null;
  const badge = BADGE[check.status] ?? BADGE.fail;
  return (
    <section aria-label="Governance journal" className="mb-4">
      <div className="mb-1 flex items-center gap-2">
        <strong className="text-sm">Governance journal</strong>
        <Badge text={badge.text} state={badge.state} />
      </div>
      <p className="m-0 text-sm break-words">{check.detail}</p>
      {check.repair && <p className="m-0 mt-1 text-sm text-text-muted break-words">{check.repair}</p>}
      <dl className="m-0 mt-2 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-sm">
        {FIELDS.map((f) => (
          <div key={f.key} className="contents">
            <dt className="text-text-muted">{f.label}</dt>
            <dd className="m-0 break-words">{shown(check.data[f.key], f.seconds)}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
