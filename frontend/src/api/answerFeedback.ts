// The labels people, automation and the online judge gave a namespace's assistant answers,
// for its admins. A module of its own, so the boot chunk never carries it.
import { post } from "../api";
import type { AnswerLabel } from "./assistantChat";

export type LabelerKind = "person" | "automation" | "judge";

/** One labeler's latest label of an answer's run. `note` is "" when there is none, when
 *  notes were not asked for, or when it is withheld: `note_withheld` says the caller does not
 *  read every namespace the answer read. */
export interface AnswerLabelItem {
  label: string;
  labeler: string;
  labeler_kind: LabelerKind;
  recorded_at: string;
  fingerprint: string;
  note: string;
  note_withheld: boolean;
  closed: boolean;
}

/** A memory or document the answer cited, in a namespace the caller reads. */
export interface AnswerCitedItem {
  kind: "document" | "memory";
  namespace: string;
  key: string;
  version: number;
}

/** One labelled answer: the label it counts, every labeler's latest label, the items it cited
 *  that the caller may open and how many others it cited. */
export interface AnswerFeedbackItem {
  run_id: string;
  answered_at: string;
  effective: { label: string; labeler_kind: LabelerKind };
  labels: AnswerLabelItem[];
  cited_items: AnswerCitedItem[];
  cited_hidden: number;
  namespaces_read_count: number;
}

/** POST /v1/assistant.feedback.list (namespace admin): one page of the namespace's labelled
 *  answers, newest first. `labels` and `labeler_kind` filter on the label each answer counts;
 *  pass `next_cursor` back as `cursor` for the next page. */
export async function listAnswerFeedback(
  body: {
    org: string;
    namespace: string;
    labels?: AnswerLabel[];
    labeler_kind?: LabelerKind;
    run_id?: string;
    include_notes?: boolean;
    limit?: number;
    cursor?: string;
    since?: string;
  },
  signal?: AbortSignal,
): Promise<{ items: AnswerFeedbackItem[]; next_cursor: string }> {
  return post("/v1/assistant.feedback.list", body, signal);
}
