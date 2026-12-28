import { useState } from "react";
import { isOrgScope, type OntologyEntry, scopeWords, starterOf } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { docsCount, docsText } from "../../lib/docsText";
import { andList } from "../../lib/format";
import { applyTerms } from "../../lib/ontologyRefusals";
import { confirmBulkReach } from "./ReachConfirm";

/** The scope's own pending terms by the starter they came from, `name@version`: the
 *  namespace's, never the org's pending terms, or at the org scope the org's. */
export function pendingByStarter(
  entries: readonly OntologyEntry[],
  own: "namespace" | "org" = "namespace",
): Map<string, OntologyEntry[]> {
  const by = new Map<string, OntologyEntry[]>();
  for (const e of entries) {
    const starter = starterOf(e.source);
    if (e.status !== "pending" || e.origin !== own || starter === null) continue;
    by.set(starter, [...(by.get(starter) ?? []), e]);
  }
  return by;
}

/**
 * Above the team vocabulary, one notice per starter whose terms are pending in the
 * namespace: "13 terms from engineering@1 are pending." with "Accept all 13 terms from
 * engineering@1", which names its starter so two notices' buttons differ. After a confirm
 * listing them, it accepts in one apply that keeps each term's source (`applyTerms`), so
 * every row still reads "From starter engineering@1". At the org scope that confirm is the
 * org plan's reach ("Accept 13 terms from engineering@1 for 14 namespaces?"), asked between
 * the plan and the apply; `onChecking` is told when the export and plan of that reach start
 * and end, for the page to say "Checking reach…", while Accept all keeps the focus, busy.
 * Only a term the fresh export still holds as pending is accepted: one another admin
 * accepted, rejected or retired after the list was read plans `same` and stays as they left
 * it, as `loom ontology accept --source` leaves it. A viewer's Accept all is unavailable
 * with the apply op's role reason. The page says the outcome: `onAccepted` with the toast's
 * sentence, which counts the terms written, `onFailed` with the failure and whether it came
 * while the reach was read (`reading`), when only the export and plan were sent.
 */
export function BulkAcceptNotice({
  scope,
  entries,
  applyReason,
  onAccepted,
  onFailed,
  onChecking,
}: {
  scope: { org: string; namespace: string };
  entries: readonly OntologyEntry[];
  /** The role reason Accept all is unavailable with; null for an admin. */
  applyReason: string | null;
  onAccepted: (said: string) => void;
  onFailed: (err: unknown, starter: string, reading: boolean) => void;
  onChecking: (on: boolean) => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const orgScope = isOrgScope(scope);
  const accept = async (starter: string, terms: OntologyEntry[]) => {
    const words = { starter };
    const ok =
      orgScope ||
      (await confirmAction({
        title: docsCount("ui.structure.bulk.confirm_title", terms.length, words),
        message: docsCount("ui.structure.bulk.confirm_body", terms.length, {
          names: andList(terms.map((t) => t.name)),
        }),
        confirmLabel: docsCount("ui.structure.bulk.accept", terms.length, words),
      }));
    if (!ok) return;
    setBusy(starter);
    // At the org scope the export and plan read the reach until it is asked, and send no write.
    let reading = orgScope;
    if (reading) onChecking(true);
    try {
      const keys = terms.map(({ kind, name }) => ({ kind, name }));
      const answer = await applyTerms(
        scope,
        keys,
        (t) => (t.status === "pending" ? { ...t, status: "accepted" } : t),
        orgScope
          ? (plan) => {
              reading = false;
              onChecking(false);
              return confirmBulkReach(starter, terms.length, plan.reach);
            }
          : undefined,
      );
      if (!answer) return;
      const { written } = answer.applied;
      onAccepted(
        written === 0
          ? docsText("ui.structure.bulk.nothing", { starter, namespace: scopeWords(scope) })
          : docsCount("ui.structure.bulk.accepted", written, words),
      );
    } catch (err) {
      onFailed(err, starter, reading);
    } finally {
      if (reading) onChecking(false);
      setBusy(null);
    }
  };
  return (
    <>
      {[...pendingByStarter(entries, orgScope ? "org" : "namespace")].map(([starter, terms]) => (
        <div key={starter} className="mt-2 flex flex-wrap items-center gap-2">
          <Alert role="status" state="info" text={docsCount("ui.structure.bulk.pending", terms.length, { starter })} />
          <Unavailable reason={applyReason}>
            {/* Busy, not disabled, while it runs: the focus stays on it, and a Cancel of the
                reach confirm gives it back there. */}
            <BusyButton
              type="secondary"
              htmlType="button"
              busy={busy === starter}
              onClick={() => {
                if (busy === null) void accept(starter, terms);
              }}
            >
              {docsCount("ui.structure.bulk.accept", terms.length, { starter })}
            </BusyButton>
          </Unavailable>
        </div>
      ))}
    </>
  );
}
