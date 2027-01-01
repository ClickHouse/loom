import { useEffect, useState } from "react";
import { Alert } from "../../components/ui";
import { isRecord } from "../../lib/guards";
import { hasOrgAdminClaim, hasPlatformAdminClaim } from "../../lib/role";
import { sharedHealth } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";

/**
 * Health's capacity class row: one warning while the deployment is past 80% of its
 * admitted class's bound, worded by the server's readiness check of the same name. It is
 * read from the `/v1/health` answer the page reads already, so it costs no request of its
 * own; that check caches its answer for five minutes. Org admins and platform admins: it
 * holds the deployment's state and no tenant's content. Apart from Deployment settings'
 * `CapacityClassPanel`, so the two pages share no chunk.
 */
export function CapacityClassIncident() {
  const whoami = useStore((s) => s.whoami);
  const sees = hasOrgAdminClaim(whoami) || hasPlatformAdminClaim(whoami);
  const [reason, setReason] = useState("");
  useEffect(() => {
    if (!sees) return;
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
  }, [sees]);
  if (!sees || !reason) return null;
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
