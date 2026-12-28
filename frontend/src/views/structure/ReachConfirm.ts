import { withRequestBound } from "../../api";
import { isOrgScope, type PlanRequest, planOntology, type Reach, scopeWords } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { docsCount, docsText, type DocsTextKey } from "../../lib/docsText";

/** The reach in the server's words, one sentence a line. */
const reachMessage = (reach: Reach | null | undefined) =>
  reach?.lines.length ? reach.lines.join("\n") : docsText("ui.structure.reach_none");

/** "14 namespaces": how many namespaces the reach counts. */
const reachedWords = (reach: Reach | null | undefined) =>
  docsCount("ui.structure.reach_namespaces", reach?.namespaces ?? 0);

/** An org-scope write of one term that asks with its reach: the term dialog's Save, a row
 *  action, or the Undo of one, where "copy" registers again the copy a follow dropped. */
export type ReachAction =
  | "save"
  | "accept"
  | "reject"
  | "retire"
  | "restore"
  | "restore_pending"
  | "hide"
  | "show"
  | "follow"
  | "copy"
  | "use_for_memory_facts"
  | "stop_using_for_memory_facts";

/** Each action's confirm button: the words of the control that asked for it. */
const REACH_LABEL: Record<ReachAction, DocsTextKey> = {
  save: "ui.structure.reach_save",
  accept: "ui.structure.accept",
  reject: "ui.structure.reject",
  retire: "ui.structure.retire",
  restore: "ui.structure.restore",
  restore_pending: "ui.structure.restore_pending",
  hide: "ui.structure.inherited.hide",
  show: "ui.structure.inherited.show",
  follow: "ui.structure.inherited.follow",
  copy: "ui.structure.reach_copy",
  use_for_memory_facts: "ui.structure.inherited.use_for_memory_facts",
  stop_using_for_memory_facts: "ui.structure.inherited.stop_using_for_memory_facts",
};

/**
 * The confirm an org-scope write of the term `name` opens once its dry run answered: the
 * action and how many namespaces it reaches ("Hide blocks for 14 namespaces?"), and the
 * reach in the server's words (who keeps a copy, who hides it, which spellings a namespace
 * term keeps), one sentence a line. `where` names the scope in a label that names it
 * ("Hide in org acme"). Answers whether to write.
 */
export function confirmReach(
  name: string,
  reach: Reach | null | undefined,
  action: ReachAction = "save",
  where = "",
): Promise<boolean> {
  return confirmAction({
    title: docsCount(`ui.structure.reach_title.${action}`, reach?.namespaces ?? 0, { name }),
    message: reachMessage(reach),
    confirmLabel: docsText(REACH_LABEL[action], { namespace: where }),
  });
}

/**
 * Whether a row action on the term `name`, or its Undo, goes ahead. At the org scope the
 * change reaches every namespace that inherits the term: its dry run (`preview`) says
 * where, and the person confirms that (`confirmReach`). In a namespace it reaches no other
 * one and goes ahead unasked, with no dry run. A dry run refuses as the change would, so a
 * refusal, like any other failure, throws before anything is asked, for the caller to say
 * as it says the change's own. `checking` is told when the dry run starts and ends, for the
 * opener to say "Checking reach…" meanwhile.
 */
export async function reachConfirmed(
  scope: { org: string; namespace: string },
  name: string,
  action: ReachAction,
  preview: () => Promise<{ reach?: Reach | null }>,
  checking: (on: boolean) => void = () => {},
): Promise<boolean> {
  if (!isOrgScope(scope)) return true;
  checking(true);
  const { reach } = await preview().finally(() => checking(false));
  return confirmReach(name, reach, action, scopeWords(scope));
}

/** The confirm of an org-scope change of several terms in one apply, from the reach of its
 *  plan: `title` words the change for the namespaces it reaches ("14 namespaces"), and
 *  `confirmLabel` is the control that asked for it. Answers whether to apply. */
export function confirmPlanReach(
  reach: Reach | null | undefined,
  title: (reached: string) => string,
  confirmLabel: string,
): Promise<boolean> {
  return confirmAction({ title: title(reachedWords(reach)), message: reachMessage(reach), confirmLabel });
}

/** The confirm of an org-scope Accept of `n` pending terms from `starter`, from the reach of
 *  the org plan of that apply. Answers whether to apply. */
export function confirmBulkReach(starter: string, n: number, reach: Reach | null | undefined): Promise<boolean> {
  return confirmPlanReach(
    reach,
    (reached) => docsCount("ui.structure.bulk.reach_title", n, { starter, reached }),
    docsCount("ui.structure.bulk.accept", n, { starter }),
  );
}

/** The confirm of an org-scope Apply file or Add starter vocabulary, "Apply 6 changes for 14
 *  namespaces?", from the plan of the `request` it sends: the review's plan also counts
 *  unticked terms and terms kept as Loom's. A failed plan throws; `signal` ends the plan and
 *  the confirm as the dialog goes. */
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
