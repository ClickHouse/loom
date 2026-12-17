// The kinds of development knowledge a memory row can be: requirement, hypothesis,
// experiment or decision, with the state its reads serve. The types mirror
// `server/memory/api/models_kinds.py`.

export type Kind = "requirement" | "hypothesis" | "experiment" | "decision";
export type SetAsideReason = "priority" | "constraint" | "scope" | "premise" | "other";

/** Why and when a row was set aside: not pursued, which is not shown wrong. */
export interface SetAside {
  reason: SetAsideReason;
  /** One line of at most 300 characters; "" for none. */
  note: string;
  /** The UTC day, `YYYY-MM-DD`. */
  on: string;
}

/** A row's kind and state, served on every read of a row of a kind; absent for a row of no
 *  kind and for a decision that is not set aside (its stage is `stage`). */
export interface KindState {
  kind: Kind;
  /** hypothesis open, supported or refuted; experiment planned or done; decision proposed
   *  or decided; "" for a requirement. */
  status: string;
  /** What set a hypothesis's status: an experiment's key, or `writer`; "" otherwise. */
  status_by: string;
  /** The UTC day of the assessment that set the status, `YYYY-MM-DD`; "" when none did. */
  status_on: string;
  set_aside?: SetAside | null;
}

/** One attributed claim about a hypothesis's status: an experiment's evidence edge, or its
 *  writer's stated status. */
export interface KindAssessment {
  source: "experiment" | "writer";
  memory_key: string;
  relation: string;
  outcome: "supported" | "refuted" | "open" | "none";
  by: string;
  at: string;
}
