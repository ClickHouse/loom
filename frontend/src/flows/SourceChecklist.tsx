import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { CHECK_OUTCOMES, CHECK_STEPS, type KnowledgeSourceCheckLine } from "../lib/knowledgeSources";

/** Each outcome's icon and its colour; the line's text holds its status word, so the icon
 *  is hidden from assistive technology. */
const OUTCOME_ICONS: Record<KnowledgeSourceCheckLine["outcome"], { name: IconName; color: string }> = {
  passed: { name: "check-in-circle", color: "var(--color-success)" },
  refused: { name: "cross", color: "var(--color-danger)" },
  attention: { name: "warning", color: "var(--color-warn)" },
};

/** A probe's checklist: one line a step, in the order it ran, each with its status word and
 *  what it found. Announced as it changes, so a check that answers is heard. */
export function SourceChecklist({ lines }: { lines: readonly KnowledgeSourceCheckLine[] }) {
  return (
    // biome-ignore lint/a11y/noRedundantRoles: Tailwind's list reset drops the list role in some browsers
    <ul role="list" aria-live="polite" aria-label="Checks" className="space-y-1 text-sm">
      {lines.map((line) => {
        const icon = OUTCOME_ICONS[line.outcome];
        // A step this build does not know reads by its name, one named like an inherited
        // property too.
        const step = Object.hasOwn(CHECK_STEPS, line.name) ? CHECK_STEPS[line.name] : line.name;
        return (
          <li key={line.name} className="flex items-start gap-1.5">
            <Icon name={icon.name} size="sm" color={icon.color} aria-hidden="true" className="mt-0.5 shrink-0" />
            <span className="min-w-0 break-words">
              <strong>{`${step}: ${CHECK_OUTCOMES[line.outcome]}.`}</strong>
              {line.detail ? <span className="text-text-muted">{` ${line.detail}`}</span> : null}
            </span>
          </li>
        );
      })}
    </ul>
  );
}
