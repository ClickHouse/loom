// A source's decision mining as the server answers it on list and inspect, worded once for
// the source card: the CLI's `inspect` prints the same lines, which both test against
// sdk/testdata/mining_view_lines.json.
import type { AppliedOption } from "../api/knowledge";
import { hoursMinutes } from "./knowledgeSources";

export interface MiningValue {
  /** The container as the selection stores it: a channel's id, a project's or a label's name. */
  id: string;
  /** The name the source's items show the caller for it; "" when none does. */
  name?: string;
}

export interface MiningView {
  mine_decisions: boolean;
  /** What the source's documents are mined as: meeting, chat, email, issue or document. */
  origin: string;
  /** origin_listed, origin_not_listed, rolling, set_by_admin, or "" for a source stored
   *  before the reason was kept. */
  default_reason: string;
  select: { field: string; values: MiningValue[] }[];
  exclude: { facet: string; values: string[] }[];
  daily_budget_usd: number;
  /** Whether the budget is the deployment's. */
  daily_budget_default: boolean;
  spent_today_usd: number;
  /** Documents waiting for the next UTC day's budget. */
  queued: number;
  /** Documents waiting to be mined, a thread's quiet period included. */
  pending: number;
  /** Mining is on and the source's documents are still being found. */
  discovering: boolean;
  quiet_period_s: number;
  /** Whether the quiet period is the deployment's. */
  quiet_period_default: boolean;
  /** A chat source's read channels waiting for a notice that says a model reads them,
   *  none of whose documents is mined until it is confirmed; absent when none waits. */
  pending_notice?: MiningPendingNotice;
  /** Why the source's documents are never mined; absent when they may be. */
  not_mined?: string;
  /** The source keeps its copies for a limited window, and its decisions go with them
   *  unless an org admin attests the terms; absent when it does not. */
  rolling?: boolean;
}

export interface MiningPendingNotice {
  count: number;
  /** The waiting channels' ids, each in the source's `channels` with status mining_pending_notice. */
  channels: string[];
  /** The SHA-256 of the source's notice, the one to post, which a confirmation pins. */
  notice_sha256: string;
}

/** The options a namespace admin sets: a field sent replaces the stored one, and one named
 *  in `reset` goes back to the deployment's default. */
export interface MiningOptionsChange {
  daily_budget_usd?: number;
  quiet_period_s?: number;
  reset?: ("daily_budget_usd" | "quiet_period_s" | "select" | "exclude")[];
}

/** The sentence after the switch, by the reason it holds; an unknown reason says none. */
const REASONS: Readonly<Record<string, (origin: string) => string>> = {
  origin_listed: (origin) => `On by default: ${origin} sources pass the decision quality check.`,
  origin_not_listed: (origin) =>
    `Off by default: ${origin} sources are not mined until their decision quality check passes.`,
  rolling: () =>
    "Off by default: this source keeps copies for a limited window, and decisions mined from it are removed with them.",
  set_by_admin: () => "Set by an admin.",
};

/** What turning mining on for a rolling source asks first, as `loom knowledge source update
 *  --mining` asks (sdk/testdata/rolling_mining_question.json). */
export const ROLLING_MINING_WARNING =
  "Decisions from this source are deleted when its window ends, confirmed or not, unless an org admin attests the terms.";
export const ROLLING_MINING_QUESTION = "Turn on decision mining?";

export const MINING_DISCOVERING =
  "Starting: finding the source's documents. Mining starts once all are found, newest first.";
export const MINING_PAUSED = "Paused: the daily budget is $0.";
/** Said, while mining is on, in place of how far the documents are, the day's spend and
 *  the queue of a source whose counts the server withheld (`counts_withheld`): the view's
 *  counts, spend and backfill then read 0 and false, which are no count. */
export const MINING_WITHHELD =
  "Mining counts and today's spend are not shown: your labels may hide documents of this namespace.";
/** MINING_WITHHELD's line for a per-item source (a mirrored or observed one), whose counts
 *  no caller is shown: the worker counts every item's documents once, whoever reads them. */
export const MINING_PER_ITEM_WITHHELD =
  "Mining counts and today's spend are not shown: each item's list decides who reads its documents.";
const DEFAULT = " (deployment default)";

const whole = (n: unknown): number => (typeof n === "number" && Number.isInteger(n) && n > 0 ? n : 0);
const documents = (n: number) => `${n} ${n === 1 ? "document" : "documents"}`;

/** `$25` for whole dollars, else `$3.10`. */
export function usdWords(value: unknown): string {
  const n = typeof value === "number" && Number.isFinite(value) ? value : 0;
  return Number.isInteger(n) ? `$${n}` : `$${n.toFixed(2)}`;
}

/** The sentence why the switch holds; "" for none. */
export function miningReason(view: Pick<MiningView, "default_reason" | "origin">): string {
  const words = REASONS[view.default_reason];
  return words ? words(view.origin || "document") : "";
}

/** How far the documents are, while mining is on: the starting line while they are found,
 *  then the documents waiting; "" for neither. MINING_WITHHELD where the counts were
 *  `withheld`, and MINING_PER_ITEM_WITHHELD for a `perItem` source, whose counts always are. */
export function miningProgress(
  view: Pick<MiningView, "mine_decisions" | "discovering" | "pending">,
  withheld = false,
  perItem = false,
): string {
  if (view.mine_decisions !== true) return "";
  if (perItem) return MINING_PER_ITEM_WITHHELD;
  if (withheld) return MINING_WITHHELD;
  if (view.discovering === true) return MINING_DISCOVERING;
  const pending = whole(view.pending);
  return pending
    ? `${documents(pending)} ${pending === 1 ? "waits" : "wait"} to be mined; a thread waits for the quiet period after its last message.`
    : "";
}

/** How many of the source's channels wait for the notice that names mining; "" for none. */
export function miningNoticeWait(view: Pick<MiningView, "pending_notice">): string {
  const waiting = whole(view.pending_notice?.count);
  return waiting ? `Waiting for the mining notice: ${waiting} ${waiting === 1 ? "channel" : "channels"}` : "";
}

/** `Mines: <field>: <name> (<id>), ...; ...` or `Mines everything`, then each facet rule
 *  that keeps documents out. */
export function miningSelection(view: Pick<MiningView, "select" | "exclude">): string {
  const fields = (view.select ?? []).flatMap((held) => {
    const values = (held?.values ?? [])
      .map((v) => {
        const id = String(v?.id ?? "");
        const name = String(v?.name ?? "");
        return name && name !== id ? `${name} (${id})` : id;
      })
      .filter(Boolean);
    return values.length ? [`${held.field}: ${values.join(", ")}`] : [];
  });
  const words = [fields.length ? `Mines: ${fields.join("; ")}` : "Mines everything"];
  for (const rule of view.exclude ?? []) {
    const values = (rule?.values ?? []).filter(Boolean);
    if (values.length) words.push(`excludes ${rule.facet}: ${values.join(", ")}`);
  }
  return words.join("; ");
}

/** The budget's lines: the budget and today's spend, or the paused line at $0. */
export function miningBudget(
  view: Pick<MiningView, "daily_budget_usd" | "daily_budget_default" | "spent_today_usd">,
  withheld = false,
): string[] {
  const budget = view.daily_budget_usd;
  if (!(typeof budget === "number" && budget > 0)) return [MINING_PAUSED];
  const daily = `Daily budget: ${usdWords(budget)}${view.daily_budget_default === false ? "" : DEFAULT}`;
  // A withheld spend reads 0, which is no spend (`miningProgress` says so).
  return withheld ? [daily] : [daily, `Spent today (UTC): ${usdWords(view.spent_today_usd)}`];
}

/** The documents queued for the next day's budget; "" for none, and where the counts were
 *  `withheld`. */
export function miningQueued(view: Pick<MiningView, "queued">, withheld = false): string {
  if (withheld) return "";
  const queued = whole(view.queued);
  return queued ? `Queued: ${documents(queued)} ${queued === 1 ? "waits" : "wait"} for the next day's budget` : "";
}

export function miningQuiet(view: Pick<MiningView, "quiet_period_s" | "quiet_period_default">): string {
  const quiet = view.quiet_period_s;
  const words = typeof quiet === "number" && Number.isInteger(quiet) && quiet > 0 ? hoursMinutes(quiet) : "none";
  return `Quiet period: ${words}${view.quiet_period_default === false ? "" : DEFAULT}`;
}

/** Every line `loom knowledge source inspect` prints for the view, which the card shows
 *  piece by piece; `withheld` where the source's counts were (`counts_withheld`), and
 *  `perItem` for a per-item source, whose counts no caller is shown (`minesPerItem`). */
export function miningLines(view: MiningView, withheld = false, perItem = false): string[] {
  if (view.not_mined) return [`Decision mining: not mined. ${view.not_mined}`];
  const head = `Decision mining: ${view.mine_decisions === true ? "on" : "off"}.`;
  const reason = miningReason(view);
  const unshown = withheld || perItem;
  return [
    reason ? `${head} ${reason}` : head,
    miningProgress(view, withheld, perItem),
    miningNoticeWait(view),
    miningSelection(view),
    ...miningBudget(view, unshown),
    miningQueued(view, unshown),
    miningQuiet(view),
  ].filter(Boolean);
}

/** The add form's mining control: the default for the source's origin sends nothing. */
export type MiningChoice = "default" | "on" | "off";
export const MINING_CHOICES: readonly { value: MiningChoice; label: string }[] = [
  { value: "default", label: "Default for this kind of source" },
  { value: "on", label: "On" },
  { value: "off", label: "Off" },
];
export const MINING_CHOICE_HELP =
  "The default is on only for the kinds of source whose decision quality check passed; the confirmation says which it took. Off: the documents are still copied and searched, and no decision is saved from them.";

/** What an add's answer says of the switch it took by default. */
export interface MiningAnswer {
  applied?: AppliedOption[] | null;
  /** The origin the default followed; sent with every default `applied` reports. */
  mining_origin?: string;
}

/** The `applied` entry of the switch an add took by default; undefined when it took none. */
function miningTaken(answer: MiningAnswer): AppliedOption | undefined {
  return (answer.applied ?? []).find((a) => a.field === "mine_decisions");
}

/** The switch an add took by default, from its answer's `applied`; null when the add sent
 *  one other than its origin's default, or took none. */
export function miningDefault(answer: MiningAnswer): boolean | null {
  const taken = miningTaken(answer);
  return taken ? taken.served === true : null;
}

/** The confirmation's line for the switch an add took by default, sent as it or not; ""
 *  when the add sent another or took none. */
export function miningAppliedLine(answer: MiningAnswer): string {
  const taken = miningTaken(answer);
  if (!taken) return "";
  if (taken.reason === "rolling") {
    return "Decision mining: off by default for a source that keeps copies for a limited window";
  }
  return taken.served === true
    ? `Decision mining: on by default for ${answer.mining_origin} sources, whose decision quality check passed`
    : `Decision mining: off by default for ${answer.mining_origin} sources until their decision quality check passes`;
}
