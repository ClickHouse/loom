import { useEffect, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Table } from "@clickhouse/click-ui/Table";
import { getOpsHealth, parseCapacityClass, type CapacityClassData, type CapacitySlo } from "../../api";
import { Alert, SectionHeading } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { ApiError } from "../../lib/errors";
import { isRecord } from "../../lib/guards";
import { useAbortableEffect } from "../../lib/hooks";
import { hasOrgAdminClaim } from "../../lib/role";
import { sharedHealth } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";

const STATE_WORDS: Record<CapacityClassData["state"], string> = {
  none_admitted: "none admitted",
  within: "within",
  near_bound: "near bound",
  above_class: "above class",
};
const STATE_BADGE: Record<CapacityClassData["state"], "neutral" | "success" | "warning"> = {
  none_admitted: "neutral",
  within: "success",
  near_bound: "warning",
  above_class: "warning",
};
const UNIT_WORDS: Record<string, string> = { ms: " ms", cpu_s: " CPU-s", docs_per_hour: " docs/h", days: " days" };

/** A target as the SLO table words it: `≤ 1,500 ms`, or `≥ 0.95` for a floor. */
export function targetText(slo: Pick<CapacitySlo, "target" | "unit" | "at_most">): string {
  return `${slo.at_most ? "≤" : "≥"} ${slo.target.toLocaleString("en-US")}${UNIT_WORDS[slo.unit] ?? ""}`;
}

/** The SLO rows pivoted by key: one row per SLO, one mark per built class, in the order the
 *  server lists them. */
export function pivoted(slos: CapacitySlo[]): { classes: string[]; rows: Map<string, Map<string, CapacitySlo>> } {
  const classes: string[] = [];
  const rows = new Map<string, Map<string, CapacitySlo>>();
  for (const s of slos) {
    if (!classes.includes(s.class)) classes.push(s.class);
    const row = rows.get(s.key) ?? new Map<string, CapacitySlo>();
    row.set(s.class, s);
    rows.set(s.key, row);
  }
  return { classes, rows };
}

/**
 * Deployment settings' capacity class: the class a platform admin declared, the
 * deployment's state against its bounds, and every published SLO with its mark per built
 * class, from the `capacity_class` check of `ops.health`. A refused read draws nothing; a
 * server that does not run the check says so.
 */
export function CapacityClassPanel() {
  const identity = useStore((s) => s.identity);
  const [data, setData] = useState<CapacityClassData | "absent" | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [refused, setRefused] = useState(false);
  const [reads, setReads] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      if (!identity?.org) return;
      setError(null);
      getOpsHealth(identity, { namespace: identity.namespace, signal })
        .then((r) => {
          if (!live()) return;
          const check = r.checks.find((c) => c.name === "capacity_class");
          if (!check) return setData("absent");
          const parsed = parseCapacityClass(check.data);
          if (parsed) setData(parsed);
          else setError(new Error(`The capacity class check answered without its data: ${check.detail}`));
        })
        .catch((e) => {
          if (!live()) return;
          if (e instanceof ApiError && e.status === 403) setRefused(true);
          else setError(e);
        });
    },
    [identity?.org, identity?.namespace, reads],
  );

  if (refused || !identity?.org) return null;
  return (
    <section className="mb-6 max-w-3xl space-y-3" aria-label="Capacity class">
      <SectionHeading label="Capacity class" />
      {error ? (
        <ListState kind="error" things="capacity class" error={error} onRetry={() => setReads((n) => n + 1)} />
      ) : data === "absent" ? (
        <p className="text-sm text-text-muted">Not reported by this server.</p>
      ) : data ? (
        <CapacityClassBody data={data} />
      ) : (
        <p className="text-sm text-text-muted">Reading the capacity class…</p>
      )}
    </section>
  );
}

function CapacityClassBody({ data }: { data: CapacityClassData }) {
  const { classes, rows } = pivoted(data.slos);
  const warns = data.state === "near_bound" || data.state === "above_class";
  const share =
    data.share !== null && data.bound_used !== null
      ? `${Math.round(data.share * 100)}% of its ${data.bound_used} bound`
      : "published SLOs read not admitted until a class run admits one";
  return (
    <>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Badge text={data.class ?? "none admitted"} state={data.class ? "info" : "neutral"} size="sm" />
        <Badge text={STATE_WORDS[data.state]} state={STATE_BADGE[data.state]} size="sm" />
        <span className="text-text-muted">{share}</span>
      </div>
      {warns && <p className="text-sm">The next class needs {data.next_run}.</p>}
      <Table
        aria-label="Published SLOs"
        size="sm"
        headers={[{ label: "SLO" }, { label: "Target" }, ...classes.map((c) => ({ label: c }))]}
        rows={[...rows].map(([key, byClass]) => {
          const first = [...byClass.values()][0];
          const same = new Set([...byClass.values()].map(targetText)).size === 1;
          return {
            id: key,
            items: [
              { label: first.label },
              { label: same ? targetText(first) : "per class" },
              ...classes.map((c) => {
                const s = byClass.get(c);
                if (!s) return { label: "" };
                const mark = s.mark === "admitted" ? "admitted" : "not admitted";
                return {
                  label: (
                    <span className="flex items-center gap-1">
                      <Badge text={mark} state={s.mark === "admitted" ? "success" : "neutral"} size="sm" />
                      {!same && <span className="text-text-muted">{targetText(s)}</span>}
                    </span>
                  ),
                };
              }),
            ],
          };
        })}
      />
    </>
  );
}

/**
 * Health's capacity class row: one warning while the deployment is past 80% of its
 * admitted class's bound, worded by the server's readiness check of the same name. It is
 * read from the `/v1/health` answer the page reads already, so it costs no request of its
 * own; that check caches its answer for five minutes. Org admins and up.
 */
export function CapacityClassIncident() {
  const whoami = useStore((s) => s.whoami);
  const seesOrg = hasOrgAdminClaim(whoami);
  const [reason, setReason] = useState("");
  useEffect(() => {
    if (!seesOrg) return;
    let live = true;
    sharedHealth()
      .then((h) => {
        if (live) setReason(capacityIncident(h));
      })
      .catch(() => {
        /* no row: the read failed, and ops.incidents lists the check */
      });
    return () => {
      live = false;
    };
  }, [seesOrg]);
  if (!seesOrg || !reason) return null;
  return (
    <section className="mb-5" aria-label="Capacity class">
      <Alert state="warning" text={incidentWords(reason)} />
    </section>
  );
}

/** The readiness reason as a sentence of the page: capitalized, a mark in words, as the
 *  SLO table words it, and led by the check's name when the reason is the readiness
 *  runner's own, such as a timeout. */
export function incidentWords(reason: string): string {
  const words = reason.replaceAll("not_admitted", "not admitted");
  if (!words.startsWith("capacity class")) return `Capacity class: ${words}`;
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The failing `capacity_class` readiness check's reason in a `/v1/health` answer; "" when it
 *  passes or is absent. */
export function capacityIncident(health: Record<string, unknown> | null): string {
  const readiness = health?.readiness;
  const checks = isRecord(readiness) ? readiness.checks : undefined;
  const check = isRecord(checks) ? checks.capacity_class : undefined;
  if (!isRecord(check) || check.ok !== false) return "";
  return typeof check.reason === "string" ? check.reason : "";
}
