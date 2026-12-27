// The decision lines every client shows (tests/fixtures/decision_lines.json), which the server
// and the chat app hold to the same bytes, and citations of its decisions for the assistant's
// tests.
import type { Citation } from "../api/assistantChat";
import { repositoryText } from "./opNames";

/** A decision as the fixture holds it: the fields the dashboard reads. */
export type FixtureDecision = { source_title: string; version: string; line: string };

export interface DecisionLines {
  citations: { id: string; decision: FixtureDecision }[];
  /** One citation per version of the decision `history` is of, in the order an answer cites them. */
  history_citations: { memory_key: string; decision: FixtureDecision }[];
  history: { versions: { citation: number; line: string }[] };
}

/** The fixture, or null in a frontend-only checkout, which has no tests tree. */
export async function decisionLines(): Promise<DecisionLines | null> {
  const text = await repositoryText("tests/fixtures", "decision_lines.json");
  return text === null ? null : (JSON.parse(text) as DecisionLines);
}

/** The fixture's decision of the citation `id`. */
export function decisionNamed(lines: DecisionLines, id: string): FixtureDecision {
  const found = lines.citations.find((c) => c.id === id);
  if (!found) throw new Error(`the fixture has no ${id} citation`);
  return found.decision;
}

const marker = (key: string, d: FixtureDecision) => `[memory:${key}@v${d.version}]`;

/** A verified citation of the decision `d` under the memory key `key`, as the stream's reader
 *  keeps it. */
export const decided = (key: string, d: FixtureDecision, over: Partial<Citation> = {}): Citation => ({
  kind: "memory",
  text: marker(key, d),
  verified: true,
  reason: "",
  ref: key,
  decision: { sourceTitle: d.source_title, line: d.line },
  ...over,
});

/** The fixture's citations of each version of its history's decision, as the reader keeps them. */
export const historyCitations = (lines: DecisionLines): Citation[] =>
  lines.history_citations.map((h) => decided(h.memory_key, h.decision));

/** The same citations as the server's `loom.citations` event sends them. */
export const servedHistoryCitations = (lines: DecisionLines) =>
  lines.history_citations.map((h) => ({
    kind: "memory",
    text: marker(h.memory_key, h.decision),
    verified: true,
    reason: "",
    ref: h.memory_key,
    decision: h.decision,
  }));
