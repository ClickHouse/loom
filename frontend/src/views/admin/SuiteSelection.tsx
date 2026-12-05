// One of a suite's two selections (memory keys, key prefixes) as a token list: each name
// with its Remove, and a field that adds one.
import { useId, useState } from "react";
import { IconButton } from "../../components/IconButton";

export function SelectionField({
  label,
  addLabel,
  names,
  onAdd,
  onRemove,
}: {
  /** The selection's name, which also names its list. */
  label: string;
  /** The add field's name: "Add a memory key". */
  addLabel: string;
  names: readonly string[];
  onAdd: (name: string) => void;
  onRemove: (name: string) => void;
}) {
  const id = useId();
  const [draft, setDraft] = useState("");
  // A key may hold a space or a comma, so the whole text is one name: Enter or leaving
  // the field adds it.
  const commit = () => {
    const name = draft.trim();
    if (name) onAdd(name);
    setDraft("");
  };
  return (
    <div>
      <div id={`${id}label`} className="text-xs text-text-muted">
        {label}
      </div>
      {/* The tracker source's repository field: Click UI has no tag input. */}
      <div className="chip-field flex min-h-8 flex-wrap items-center">
        {names.length > 0 && (
          <ul aria-labelledby={`${id}label`} className="m-0 flex min-w-0 list-none flex-wrap items-center gap-1 p-0">
            {names.map((n) => (
              <li
                key={n}
                className="inline-flex min-w-0 items-center gap-1 rounded-full bg-surface-3 pl-2 font-mono text-xs"
              >
                <span className="min-w-0 break-all">{n}</span>
                <IconButton icon="cross" size="xs" label={`Remove ${n}`} onClick={() => onRemove(n)} />
              </li>
            ))}
          </ul>
        )}
        <input
          aria-label={addLabel}
          className="min-w-32 flex-1 bg-transparent font-mono text-sm"
          value={draft}
          placeholder={addLabel}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key !== "Enter") return;
            e.preventDefault(); // inside a dialog's form, Enter adds the name and sends nothing
            commit();
          }}
          onBlur={commit}
        />
      </div>
    </div>
  );
}
