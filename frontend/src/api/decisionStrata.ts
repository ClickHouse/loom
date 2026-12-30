// The decision sample client: a namespace's measurement task of mined decisions, which an
// admin draws, reads, reports on and closes (`decisionSample`), and the sampled items a
// writer claims, reads, labels, adjudicates and gives back (`decisionLabel`). Mirrors
// server/knowledge/api/models_decision_strata.py; imported by path, so it loads with the
// Review queue's Decisions tab, the Regression suites page and Health, not at
// boot.
import { post, type RequestOpts } from "../api";

type Scope = { org: string; namespace: string };

/** Where a decision was mined from. */
export type StratumOrigin = "meeting" | "chat" | "email" | "issue" | "document";

/** The five origins, in the order every list and table shows them. */
export const STRATUM_ORIGINS: readonly StratumOrigin[] = ["meeting", "chat", "email", "issue", "document"];

/** `origins` in that order, then any a later server adds, as served. */
export const inOriginOrder = (origins: readonly string[]): string[] => [
  ...STRATUM_ORIGINS.filter((o) => origins.includes(o)),
  ...origins.filter((o) => !(STRATUM_ORIGINS as readonly string[]).includes(o)),
];

/** The rule a sample is drawn by; an unset field takes the server's default. */
export interface SampleRule {
  origins: StratumOrigin[];
  precision_per_origin: number;
  documents_per_origin: number;
  linked: boolean;
  since?: string | null;
  until?: string | null;
  sources: string[];
  /** 0 to 2^53 - 1, so a JS number holds every seed exactly. */
  seed?: number | null;
}

/** One origin's progress through the task. */
export interface OriginProgress {
  precision_drawn: number;
  precision_reviewed: number;
  documents_drawn: number;
  linked_drawn: number;
  claimed: number;
  labelled_twice: number;
  adjudicated: number;
  left: number;
  short: number;
}

export type FigureState = "pass" | "fail" | "too_few" | "not_measured";

/** One figure: hits over items, with its Wilson 95% interval and its state at the gate. */
export interface Figure {
  hits: number;
  n: number;
  value: number | null;
  ci_low: number | null;
  ci_high: number | null;
  state: FigureState;
}

export interface OriginFigures {
  decision_precision: Figure;
  maker_precision: Figure;
  owner_precision: Figure;
  due_precision: Figure;
  decision_recall: Figure;
  owner_recall: Figure;
  lineage_precision: Figure;
  lineage_recall: Figure;
}

export interface SourceFigures {
  decision_precision: Figure;
  decision_recall: Figure;
}

export type TaskState = "open" | "closed" | "none";

/** `decision_sample`'s answer: the task, its progress per origin and its stored report. */
export interface DecisionSample {
  task_id: string;
  state: TaskState;
  rule: SampleRule | null;
  rule_text: string;
  drawn_at: string | null;
  origins: Record<string, OriginProgress>;
  hidden_items: number;
  figures: Record<string, OriginFigures>;
  by_source: Record<string, SourceFigures>;
  below_gate: string[];
  reported_at: string | null;
  /** On a `report` answer, the items and decisions the caller's access admits that its
   *  figures count and not every admin reads: per-item ones, and those that carry a label.
   *  The stored report counts none, so `get` answers 0. */
  caller_counted: number;
  /** On a `report` answer, the items it left out because a copy's access could not be
   *  checked now, that a figure might count: the item's own copy, or that of the item its
   *  decision, or a per-item decision quoting it, governs from. On a `get` answer, the
   *  precision items whose review in the mirror `precision_reviewed` left out for that
   *  reason and on which no review it read stands. */
  caller_unchecked: number;
  /** The origins whose public stratum passed the gate, on every answer. */
  public_default_origins: string[];
}

export type SampleAction = "draw" | "get" | "report" | "close";

/** POST /v1/knowledge.suites.decision_sample: `draw` a task by `rule`, `get` the latest
 *  task with its stored report, `report` to compute and store its figures, or `close` it.
 *  `task_id` '' names the open task, else the newest closed one. */
export async function decisionSample(
  scope: Scope,
  action: SampleAction,
  opts: RequestOpts & { taskId?: string; rule?: Partial<SampleRule> } = {},
): Promise<DecisionSample> {
  return post<DecisionSample>(
    "/v1/knowledge.suites.decision_sample",
    {
      org: scope.org,
      namespace: scope.namespace,
      action,
      ...(action === "draw" ? { rule: opts.rule ?? {} } : { task_id: opts.taskId ?? "" }),
    },
    opts.signal,
  );
}

/** Characters [start, end) of turn `turn` (from 1), or of the item's text at turn 0; both
 *  -1 mark the whole turn, which for a person means its speaker. */
export interface LabelSpan {
  turn: number;
  start: number;
  end: number;
}

/** Another item of the same set, which states the same decision at `span`. */
export interface LabelPointer {
  item_id: string;
  span: LabelSpan;
}

/** One decision of a label: references only, never the item's words. */
export interface GoldDecision {
  ref: string;
  support: LabelSpan[];
  maker?: LabelSpan | null;
  owner?: LabelSpan | null;
  due?: string | null;
  same_as: LabelPointer[];
}

export type LabelItemState =
  | "claimed"
  | "labelled"
  | "agreed"
  | "needs_adjudication"
  | "adjudicated"
  | "reviewed"
  | "drifted";

export type ItemKind = "labelling" | "precision";

/** A sampled item as its labeller reads it, by reference. */
export interface LabelItem {
  item_id: string;
  item_kind: ItemKind;
  origin: StratumOrigin;
  namespace: string;
  access: "namespace" | "per_item";
  source_uri: string;
  revision: number;
  set_id: string;
  memory_id: string;
  memory_key: string;
  state: LabelItemState;
  turns: number;
  label: GoldDecision[];
  label_version: number;
  other_labels: GoldDecision[][];
}

/** `decision_label`'s answer: the task acted on and its state, and the items read. */
export interface DecisionLabels {
  task_id: string;
  task_state: TaskState;
  items: LabelItem[];
  none_left: boolean;
  /** Where a `list` page or a claim stopped, for the next call to read on from; '' once
   *  nothing is left. */
  next_cursor: string;
}

export type LabelAction = "list" | "claim" | "get" | "label" | "adjudicate" | "release";

/** The sets a `list` page holds: the operation's largest page. */
const LIST_PAGE = 50;

/** POST /v1/knowledge.suites.decision_label, as a labeller: `list` every item you hold,
 *  page after page; `claim` up to `count` sets (documents) or items (decisions), claiming
 *  on from where each claim stopped until it took `count` or read every set left; `get`
 *  one; `label` or `adjudicate` it over `ifVersion`, naming in `revisions` the revision
 *  each item the decisions are read from was read at; or `release` its set. `taskId` ''
 *  names the open task. */
export async function decisionLabel(
  scope: Scope,
  action: LabelAction,
  opts: RequestOpts & {
    taskId?: string;
    itemKind?: ItemKind;
    count?: number;
    itemId?: string;
    decisions?: GoldDecision[];
    revisions?: Record<string, number>;
    ifVersion?: number;
  } = {},
): Promise<DecisionLabels> {
  const body: Record<string, unknown> = {
    org: scope.org,
    namespace: scope.namespace,
    task_id: opts.taskId ?? "",
    action,
  };
  const send = (more: Record<string, unknown> = {}) =>
    post<DecisionLabels>("/v1/knowledge.suites.decision_label", { ...body, ...more }, opts.signal);
  if (action === "list" || action === "claim") {
    body.item_kind = opts.itemKind ?? "labelling";
    const count = opts.count ?? 5;
    const items: LabelItem[] = [];
    const sets = new Set<string>();
    let answer: DecisionLabels;
    let cursor = "";
    do {
      answer = await send(action === "list" ? { limit: LIST_PAGE, cursor } : { count: count - sets.size, cursor });
      for (const item of answer.items) {
        items.push(item);
        sets.add(item.set_id);
      }
      cursor = answer.next_cursor;
    } while (cursor && (action === "list" || sets.size < count));
    // Nothing is left only when no call of the claim took a set.
    return { ...answer, items, none_left: items.length === 0 && answer.none_left, next_cursor: "" };
  }
  if (opts.itemId !== undefined) body.item_id = opts.itemId;
  if (action === "label" || action === "adjudicate") {
    body.decisions = opts.decisions ?? [];
    body.revisions = opts.revisions ?? {};
    body.if_version = opts.ifVersion ?? 0;
  }
  return send();
}
