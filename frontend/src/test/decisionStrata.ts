// Answers of the two decision sample operations, as the server serves them, for the tests
// of Sample mode, Decision labelling and the Decision quality card.
import type {
  DecisionLabels,
  DecisionSample,
  Figure,
  LabelItem,
  OriginFigures,
  OriginProgress,
} from "../api/decisionStrata";

export const figure = (over: Partial<Figure> = {}): Figure => ({
  hits: 41,
  n: 50,
  value: 0.82,
  ci_low: 0.69,
  ci_high: 0.9,
  state: "pass",
  ...over,
});

const OVER_NONE = { hits: 0, n: 0, value: null, ci_low: null, ci_high: null } as const;
// A report gates every figure at 30 items, so a figure over none reads too few.
const NONE_YET = figure({ ...OVER_NONE, state: "too_few" });
// Only a people figure of a report stored by a build whose review could not correct that
// field reads not measured.
const NOT_MEASURED = figure({ ...OVER_NONE, state: "not_measured" });

export const originFigures = (over: Partial<OriginFigures> = {}): OriginFigures => ({
  decision_precision: figure(),
  maker_precision: figure({ hits: 3, n: 4, value: 0.75, ci_low: 0.3, ci_high: 0.95, state: "too_few" }),
  owner_precision: figure({ hits: 30, n: 31, value: 0.97, ci_low: 0.84, ci_high: 0.99 }),
  due_precision: NOT_MEASURED,
  decision_recall: figure({ hits: 20, n: 40, value: 0.5, ci_low: 0.35, ci_high: 0.65, state: "fail" }),
  owner_recall: figure({ hits: 12, n: 18, value: 0.67, ci_low: 0.44, ci_high: 0.84, state: "too_few" }),
  lineage_precision: NONE_YET,
  lineage_recall: NONE_YET,
  ...over,
});

export const progress = (over: Partial<OriginProgress> = {}): OriginProgress => ({
  precision_drawn: 100,
  precision_reviewed: 12,
  precision_unread: 0,
  documents_drawn: 30,
  linked_drawn: 7,
  claimed: 4,
  labelled_twice: 3,
  adjudicated: 1,
  left: 0,
  short: 0,
  ...over,
});

/** An open task of meetings and chat, not reported yet. */
export const sample = (over: Partial<DecisionSample> = {}): DecisionSample => ({
  task_id: "t-1",
  state: "open",
  rule: null,
  rule_text: "",
  drawn_at: "2026-11-02T09:00:00Z",
  origins: { meeting: progress(), chat: progress({ precision_drawn: 80, labelled_twice: 0, adjudicated: 0 }) },
  hidden_items: 0,
  figures: {},
  by_source: {},
  below_gate: [],
  reported_at: null,
  caller_counted: 0,
  caller_unchecked: 0,
  public_default_origins: ["meeting"],
  ...over,
});

/** A namespace that never drew. */
export const NO_SAMPLE_DRAWN = sample({ task_id: "", state: "none", origins: {}, drawn_at: null });

/** The open task with its stored report: meetings measured, decision recall below the gate. */
export const REPORTED = sample({
  reported_at: "2026-11-20T10:00:00Z",
  figures: { meeting: originFigures() },
  by_source: {
    "acme-meetings": {
      decision_precision: figure(),
      decision_recall: figure({ hits: 20, n: 40, value: 0.5, ci_low: 0.35, ci_high: 0.65, state: "fail" }),
    },
  },
  below_gate: ["meeting"],
});

export const labelItem = (over: Partial<LabelItem> = {}): LabelItem => ({
  item_id: "i-1",
  item_kind: "labelling",
  origin: "meeting",
  namespace: "team",
  access: "namespace",
  source_uri: "meet://weekly-planning",
  revision: 3,
  set_id: "i-1",
  memory_id: "",
  memory_key: "",
  state: "claimed",
  turns: 2,
  label: [],
  label_version: 0,
  other_labels: [],
  ...over,
});

export const labels = (items: LabelItem[] = [], over: Partial<DecisionLabels> = {}): DecisionLabels => ({
  task_id: "t-1",
  task_state: "open",
  items,
  none_left: false,
  next_cursor: "",
  ...over,
});

/** The writer's answer while no task is open. */
export const NO_TASK = labels([], { task_id: "", task_state: "none" });
