import { withRequestBound } from "../../api";
import { type PlanRequest, planOntology, type Reach } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { docsCount, docsText } from "../../lib/docsText";

/** The reach in the server's words, one sentence a line. */
const reachMessage = (reach: Reach | null | undefined) =>
  reach?.lines.length ? reach.lines.join("\n") : docsText("ui.structure.reach_none");

/** "14 namespaces": how many namespaces the reach counts. */
const reachedWords = (reach: Reach | null | undefined) =>
  docsCount("ui.structure.reach_namespaces", reach?.namespaces ?? 0);

/**
 * The confirm an org-scope save opens once its dry run answered: how many namespaces the
 * change reaches, and the reach in the server's words (who keeps a copy, who hides it, which
 * spellings a namespace term keeps), one sentence a line. Answers whether to save.
 */
export function confirmReach(name: string, reach: Reach | null | undefined): Promise<boolean> {
  return confirmAction({
    title: docsCount("ui.structure.reach_title", reach?.namespaces ?? 0, { name }),
    message: reachMessage(reach),
    confirmLabel: docsText("ui.structure.reach_save"),
  });
}

/** The confirm of an org-scope Accept of `n` pending terms from `starter`, from the reach of
 *  the org plan of that apply. Answers whether to apply. */
export function confirmBulkReach(starter: string, n: number, reach: Reach | null | undefined): Promise<boolean> {
  return confirmAction({
    title: docsCount("ui.structure.bulk.reach_title", n, { starter, reached: reachedWords(reach) }),
    message: reachMessage(reach),
    confirmLabel: docsCount("ui.structure.bulk.accept", n, { starter }),
  });
}

/** The confirm the primary of an org-scope Apply file or Add starter vocabulary opens:
 *  "Apply 6 changes for 14 namespaces?", its confirm named as that primary. The reach is
 *  that of `org.plan_ontology` on the `request` the primary sends, not of the plan the
 *  review shows, which also counts unticked terms and terms kept as Loom's. Answers whether
 *  to apply the `n` changes; a failed plan throws, and nothing is asked. `signal`, aborted
 *  as the dialog goes, stops the plan and dismisses the confirm, so none opens over another
 *  page; the plan still ends after 60 s, as every read does, so a stalled one does not keep
 *  the primary busy and the dialog's controls held. `checking` is told when the plan starts
 *  and when it ends. */
export async function confirmApplyReach(
  what: "file" | "starter",
  n: number,
  scope: { org: string; namespace: string },
  request: PlanRequest,
  signal: AbortSignal | undefined,
  checking: (on: boolean) => void,
): Promise<boolean> {
  checking(true);
  const { reach } = await planOntology(scope, request, { signal: withRequestBound(signal) }).finally(() =>
    checking(false),
  );
  const [title, label] =
    what === "file"
      ? (["ui.structure.review.reach_title", "ui.structure.review.apply"] as const)
      : (["ui.structure.starter.reach_title", "ui.structure.starter.apply"] as const);
  return confirmAction({
    title: docsCount(title, n, { reached: reachedWords(reach) }),
    message: reachMessage(reach),
    confirmLabel: docsCount(label, n),
    signal,
  });
}
