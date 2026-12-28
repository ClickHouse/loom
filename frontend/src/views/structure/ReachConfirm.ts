import { withRequestBound } from "../../api";
import {
  isOrgScope,
  type OntologyPlan,
  type PlanRequest,
  planOntology,
  type Reach,
  scopeWords,
} from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { toastErrorLine } from "../../components/Toast";
import { docsCount, docsText, type DocsTextKey } from "../../lib/docsText";
import { humanizeError, isRolloutIncomplete } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { isOpAbsent } from "../../lib/opAbsent";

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

/** What an org-scope confirm says of the change before its reach: what the change does, as
 *  the same change's namespace confirm says it, and `danger` where that confirm has it.
 *  `signal` dismisses the confirm, answered no, as the dialog that asked goes. */
export interface ReachLead {
  lead?: string;
  danger?: boolean;
  signal?: AbortSignal;
}

/** A dry run's failure that the change itself would meet, for the caller to say as the
 *  change's own: a refusal (422), a term changed since it was read (409), a release not yet
 *  on every server, or a server without the op. */
export const refusedAsTheChange = (err: unknown): boolean =>
  isOpAbsent(err) ||
  isRolloutIncomplete(err) ||
  (err instanceof ApiError && (err.status === 409 || err.status === 422));

/**
 * An org-scope dry run that failed short of a refusal (a lost connection, a timeout, a
 * server error): only the dry run was sent, so nothing was saved. Its message is the line
 * for it, "Could not check where customer reaches. Nothing was saved.", and its `cause` the
 * dry run's failure, which the caller words after it as a read.
 */
export class ReachUnread extends Error {
  constructor(name: string, cause: unknown) {
    super(docsText("ui.structure.reach_failed_named", { name }), { cause });
  }
}

/** The toast of a dry run that failed short of a refusal: `said` names what could not be
 *  checked and says nothing was saved, and the failure follows worded as a read, since a
 *  dry run writes nothing. */
export function toastDryRunFailed(said: string, err: unknown): void {
  toastErrorLine(`${said} ${humanizeError(err, { bare: true, read: true })}`, err);
}

/** What a confirm reads of an org-scope dry run's answer. */
export interface DryRun {
  reach?: Reach | null;
  consequence?: string;
}

/** The actions whose reach lines say where memory facts follow the change, but not which
 *  spellings start or stop reading as the relation: their dry run's consequence names
 *  those. `confirmReach` puts it above the reach, so the Use row action
 *  (`memoryFactsConfirmed`), Stop using and each one's Undo (`reachConfirmed`) say it alike. */
const CONSEQUENCE_LEADS: ReadonlySet<ReachAction> = new Set(["use_for_memory_facts", "stop_using_for_memory_facts"]);

/**
 * The confirm an org-scope write of the term `name` opens once its dry run answered: the
 * action and how many namespaces it reaches ("Hide blocks for 14 namespaces?"), and the
 * reach in the server's words (who keeps a copy, who hides it, which spellings a namespace
 * term keeps), one sentence a line, after `lead` when given and, for a memory-facts action,
 * the dry run's consequence. `where` names the scope in a label that names it ("Hide in org
 * acme"). Answers whether to write.
 */
export function confirmReach(
  name: string,
  { reach, consequence }: DryRun,
  action: ReachAction,
  where: string,
  { lead, danger, signal }: ReachLead = {},
): Promise<boolean> {
  // A caller's lead goes above the consequence rather than replacing it: a memory-facts
  // confirm without its consequence would not say which spellings change.
  const lines = [lead, CONSEQUENCE_LEADS.has(action) ? consequence : undefined, reachMessage(reach)];
  return confirmAction({
    title: docsCount(`ui.structure.reach_title.${action}`, reach?.namespaces ?? 0, { name }),
    message: lines.filter(Boolean).join("\n"),
    confirmLabel: docsText(REACH_LABEL[action], { namespace: where }),
    danger,
    signal,
  });
}

/**
 * Whether a row action on the term `name`, or its Undo, goes ahead. At the org scope the
 * change reaches every namespace that inherits the term: its dry run (`preview`) says
 * where, and the person confirms that (`confirmReach`), after `ask.lead`. In a namespace it
 * reaches no other one and goes ahead unasked, with no dry run. A dry run refuses as the
 * change would, so a refusal throws before anything is asked, for the caller to say as it
 * says the change's own; any other failure throws as `ReachUnread`, since only the dry run
 * was sent. `checking` is told when the dry run starts and ends, for the opener to say
 * "Checking reach…" meanwhile.
 */
export async function reachConfirmed(
  scope: { org: string; namespace: string },
  name: string,
  action: ReachAction,
  preview: () => Promise<DryRun>,
  checking: (on: boolean) => void = () => {},
  ask: ReachLead = {},
): Promise<boolean> {
  if (!isOrgScope(scope)) return true;
  checking(true);
  const answer = await preview()
    .catch((err: unknown) => {
      throw refusedAsTheChange(err) ? err : new ReachUnread(name, err);
    })
    .finally(() => checking(false));
  return confirmReach(name, answer, action, scopeWords(scope), ask);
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

/** How an org-scope Apply file or Add starter vocabulary goes on from its reach: confirmed,
 *  cancelled, or `unchanged` when what it sends changes no term now, which asks nothing. */
export type ApplyReach = "confirmed" | "cancelled" | "unchanged";

/** The confirm of an org-scope Apply file or Add starter vocabulary, "Apply 6 changes for 14
 *  namespaces?", from the plan of the `request` it sends, which `changes` counts as the
 *  dialog counts its primary: the review's plan also counts unticked terms, terms kept as
 *  Loom's and terms Loom changed since. A failed plan throws; `signal` ends the plan and the
 *  confirm as the dialog goes. */
export async function confirmApplyReach(
  what: "file" | "starter",
  scope: { org: string; namespace: string },
  request: PlanRequest,
  changes: (plan: OntologyPlan) => number,
  signal: AbortSignal | undefined,
  checking: (on: boolean) => void,
): Promise<ApplyReach> {
  checking(true);
  const planned = await planOntology(scope, request, { signal: withRequestBound(signal) }).finally(() =>
    checking(false),
  );
  const n = changes(planned);
  // The server answers no reach for such a plan, and there is nothing to confirm.
  if (n === 0) return "unchanged";
  const [title, label] =
    what === "file"
      ? (["ui.structure.review.reach_title", "ui.structure.review.apply"] as const)
      : (["ui.structure.starter.reach_title", "ui.structure.starter.apply"] as const);
  const ok = await confirmAction({
    title: docsCount(title, n, { reached: reachedWords(planned.reach) }),
    message: reachMessage(planned.reach),
    confirmLabel: docsCount(label, n),
    signal,
  });
  return ok ? "confirmed" : "cancelled";
}
