// A source's decision mining as the server answers it on list and inspect, worded once for
// the source card: the CLI's `inspect` prints the same lines, which both test against
// sdk/testdata/mining_view_lines.json.
import type { AppliedOption } from "../api/knowledge";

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
  /** origin_listed, origin_not_listed, set_by_admin, or "" for a source stored before the
   *  reason was kept. */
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
  /** Why the source's documents are never mined; absent when they may be. */
  not_mined?: string;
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
  set_by_admin: () => "Set by an admin.",
};

export const MINING_DISCOVERING =
  "Starting: finding the source's documents. Mining starts once all are found, newest first.";
export const MINING_PAUSED = "Paused: the daily budget is $0.";
const DEFAULT = " (deployment default)";

const whole = (n: unknown): number => (typeof n === "number" && Number.isInteger(n) && n > 0 ? n : 0);
const documents = (n: number) => `${n} ${n === 1 ? "document" : "documents"}`;

/** `$25` for whole dollars, else `$3.10`. */
export function usdWords(value: unknown): string {
  const n = typeof value === "number" && Number.isFinite(value) ? value : 0;
  return Number.isInteger(n) ? `$${n}` : `$${n.toFixed(2)}`;
}

/** `2 h 30 min`, `2 h`, `45 min` or `30 s`: whole hours and minutes, seconds under one. */
export function spanWords(seconds: number): string {
  if (seconds < 60) return `${Math.max(seconds, 0)} s`;
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (!hours) return `${rest} min`;
  return rest ? `${hours} h ${rest} min` : `${hours} h`;
}

/** The sentence why the switch holds; "" for none. */
export function miningReason(view: Pick<MiningView, "default_reason" | "origin">): string {
  const words = REASONS[view.default_reason];
  return words ? words(view.origin || "document") : "";
}

/** How far the documents are, while mining is on: the starting line while they are found,
 *  then the documents waiting; "" for neither. */
export function miningProgress(view: Pick<MiningView, "mine_decisions" | "discovering" | "pending">): string {
  if (view.mine_decisions !== true) return "";
  if (view.discovering === true) return MINING_DISCOVERING;
  const pending = whole(view.pending);
  return pending
    ? `${documents(pending)} ${pending === 1 ? "waits" : "wait"} to be mined; a thread waits for the quiet period after its last message.`
    : "";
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
): string[] {
  const budget = view.daily_budget_usd;
  if (!(typeof budget === "number" && budget > 0)) return [MINING_PAUSED];
  return [
    `Daily budget: ${usdWords(budget)}${view.daily_budget_default === false ? "" : DEFAULT}`,
    `Spent today (UTC): ${usdWords(view.spent_today_usd)}`,
  ];
}

/** The documents queued for the next day's budget; "" for none. */
export function miningQueued(view: Pick<MiningView, "queued">): string {
  const queued = whole(view.queued);
  return queued ? `Queued: ${documents(queued)} ${queued === 1 ? "waits" : "wait"} for the next day's budget` : "";
}

export function miningQuiet(view: Pick<MiningView, "quiet_period_s" | "quiet_period_default">): string {
  const quiet = view.quiet_period_s;
  const words = typeof quiet === "number" && Number.isInteger(quiet) && quiet > 0 ? spanWords(quiet) : "none";
  return `Quiet period: ${words}${view.quiet_period_default === false ? "" : DEFAULT}`;
}

/** Every line `loom knowledge source inspect` prints for the view, which the card shows
 *  piece by piece. */
export function miningLines(view: MiningView): string[] {
  if (view.not_mined) return [`Decision mining: not mined. ${view.not_mined}`];
  const head = `Decision mining: ${view.mine_decisions === true ? "on" : "off"}.`;
  const reason = miningReason(view);
  return [
    reason ? `${head} ${reason}` : head,
    miningProgress(view),
    miningSelection(view),
    ...miningBudget(view),
    miningQueued(view),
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

/** The `mine_decisions` a choice sends: none for the default. */
export function miningChoiceBody(choice: MiningChoice): { mine_decisions?: boolean } {
  return choice === "default" ? {} : { mine_decisions: choice === "on" };
}

/** The confirmation's line for the switch an add took by default, from its answer's
 *  `applied`; "" when the add sent one or took none. */
export function miningAppliedLine(answer: { applied?: AppliedOption[] | null; mining_origin?: string }): string {
  const taken = (answer.applied ?? []).find((a) => a.field === "mine_decisions");
  if (!taken) return "";
  const origin = answer.mining_origin || "these";
  return taken.served === true
    ? `Decision mining: on by default for ${origin} sources, whose decision quality check passed`
    : `Decision mining: off by default for ${origin} sources until their decision quality check passes`;
}
