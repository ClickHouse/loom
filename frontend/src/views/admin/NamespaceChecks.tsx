import { useId, useState } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { ANSWER_SET_FILTER, ANSWER_SET_NO_MATCH } from "../../lib/answerSetWords";

/** Past this many names the group gets its filter. */
const FILTER_FROM = 10;

/**
 * Namespaces to tick, one checkbox a name in the order given, in a group named "Namespaces"
 * that scrolls past its height. A list of more than FILTER_FROM names gets a filter above
 * it: the group then shows the names that contain the typed text, in any case, and every
 * ticked name, so a tick is never out of the list. The group keeps its name with no box to
 * show, and says whether there is no name to choose or none that matches.
 */
export function NamespaceChecks({
  names,
  chosen,
  onChange,
  disabled,
  hint,
}: {
  names: string[];
  chosen: string[];
  onChange: (chosen: string[]) => void;
  disabled?: boolean;
  /** A fixed line under the group that says what it lists (`aria-describedby`). */
  hint?: string;
}) {
  const id = useId();
  const [typed, setTyped] = useState("");
  const filters = names.length > FILTER_FROM;
  // A text typed before the list shrank filters nothing once its field is gone.
  const q = filters ? typed.trim().toLowerCase() : "";
  const shown = names.filter((n) => !q || chosen.includes(n) || n.toLowerCase().includes(q));
  return (
    <div className="space-y-2">
      {filters && (
        <TextField
          id={`${id}-filter`}
          label={ANSWER_SET_FILTER}
          value={typed}
          onChange={setTyped}
          disabled={disabled}
        />
      )}
      <div>
        {/* 4 px of room inside the scroll box, for a checkbox's focus ring. */}
        <fieldset className="max-h-48 space-y-1 overflow-y-auto p-1" aria-describedby={hint ? `${id}-hint` : undefined}>
          <legend className="text-sm font-medium">Namespaces</legend>
          {shown.map((ns) => (
            <Checkbox
              key={ns}
              label={ns}
              checked={chosen.includes(ns)}
              disabled={disabled}
              onCheckedChange={(on) => onChange(on === true ? [...chosen, ns] : chosen.filter((n) => n !== ns))}
            />
          ))}
          {shown.length === 0 && (
            <p className="m-0 text-xs text-text-muted">
              {names.length === 0 ? "No namespaces to choose from." : ANSWER_SET_NO_MATCH}
            </p>
          )}
        </fieldset>
        {hint && (
          <p id={`${id}-hint`} className="mt-1 text-xs text-text-muted">
            {hint}
          </p>
        )}
      </div>
    </div>
  );
}
