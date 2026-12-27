import type { DecisionProposedRevision } from "../api";
import { ORIGIN_WORDS } from "../lib/decisionWords";
import { listTimeTitle, utcDate } from "../lib/format";
import { SaidBy } from "./DecisionTrust";

// A proposed revision of a decision: where it was said and when, what it changes and the
// quotes it rests on. The Decisions tab's row and the memory drawer show it alike; a list
// that serves no words of the decision (its sensitivity is high) names the changed fields
// and who said the quotes, and no words.

/** A changed field's name, as the table's Field column reads it. */
const FIELD_WORDS: Record<string, string> = {
  outcome: "Outcome",
  reasoning: "Reasoning",
  alternatives: "Alternatives",
  scenario: "Scenario",
  decision_maker: "Decision maker",
  owner: "Owner",
  due: "Due",
};

export const STALE_REVISION_LINE = "The decision changed after this was proposed.";

/** "Proposed revision from Release planning, said Nov 4, 2026": the stating document by its
 *  title, or by where it came from when its title cannot be read. */
export function revisionHeading(r: DecisionProposedRevision): string {
  const from = r.source.title ? `from ${r.source.title}` : ORIGIN_WORDS[r.source.origin].from;
  const said = utcDate(r.said_at);
  return `Proposed revision ${from}${said ? `, said ${said}` : ""}`;
}

/** What the revision changes: Field, Current and Proposed, or the Field column alone where
 *  the read serves no words (`masked`). */
export function RevisionChanges({ revision, masked }: { revision: DecisionProposedRevision; masked: boolean }) {
  return (
    <table className="native-table mt-2 text-sm">
      <caption className="sr-only">Proposed changes</caption>
      <thead>
        <tr>
          <th scope="col">Field</th>
          {!masked && <th scope="col">Current</th>}
          {!masked && <th scope="col">Proposed</th>}
        </tr>
      </thead>
      <tbody>
        {revision.changes.map((c) => (
          <tr key={c.field}>
            <th scope="row" className="font-normal">
              {FIELD_WORDS[c.field] ?? c.field}
            </th>
            {!masked && <td className="[overflow-wrap:anywhere]">{c.current || "—"}</td>}
            {!masked && <td className="[overflow-wrap:anywhere]">{c.proposed || "—"}</td>}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** The revision: its heading, the stale line, the changes and its quotes, each quote with
 *  who said it and when (and no words where `masked`). */
export function ProposedRevisionView({ revision, masked }: { revision: DecisionProposedRevision; masked: boolean }) {
  const origin = revision.source.origin;
  return (
    <div className="mt-2 rounded border border-border p-2">
      <p className="m-0 text-sm font-medium [overflow-wrap:anywhere]">
        {revisionHeading(revision)}
        {revision.said_at && <span className="sr-only"> ({listTimeTitle(revision.said_at)})</span>}
      </p>
      {revision.stale && <p className="m-0 mt-1 text-sm text-text-muted">{STALE_REVISION_LINE}</p>}
      <RevisionChanges revision={revision} masked={masked} />
      {revision.quotes.length > 0 && (
        <ul className="m-0 mt-2 list-none space-y-2 p-0 text-sm">
          {revision.quotes.map((q, i) => (
            <li key={i} className={masked || !q.text ? undefined : "border-l-2 border-border pl-3"}>
              {!masked && q.text && <span className="[overflow-wrap:anywhere]">{q.text}</span>}
              <SaidBy quote={q} origin={origin} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
