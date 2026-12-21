import type { CardLintFinding } from "../api/catalog";
import { adviceWords } from "../lib/catalogCard";

/** A card's lint findings as rows: their words, the field and the matched text, the rule
 *  id in mono. The Edit card dialog and the repository documents form list a refusal's and
 *  a save's advice this way; a catalogue card, whose list holds both, sets `actions` to lead
 *  each row with Refused or Advice. */
export function CardFindings({
  findings,
  label,
  actions = false,
}: {
  findings: readonly CardLintFinding[];
  label: string;
  actions?: boolean;
}) {
  return (
    <ul aria-label={label} className="space-y-0.5 text-sm">
      {findings.map((f) => (
        <li key={`${f.rule}/${f.field}/${f.detail}`}>
          {actions && `${f.action === "refuse" ? "Refused" : "Advice"}: `}
          {`${adviceWords(f.rule)} · `}
          <span>{f.field}</span>
          {" · "}
          <span>{f.detail}</span> <span className="font-mono text-xs text-text-muted">{f.rule}</span>
        </li>
      ))}
    </ul>
  );
}
