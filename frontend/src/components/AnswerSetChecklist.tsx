import { useId, useMemo, useState, type ReactNode } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { MyNamespaceEntry } from "../api";
import { atLimit, filtered, nameLabel, type PickerGroup } from "../lib/answerSet";
import { ANSWER_SET_LIMIT, ANSWERS_TAB_UNREADABLE } from "../lib/answerSetWords";
import { collectionTitleOf } from "../lib/collectionPlaces";
import { repeatedLooks } from "../lib/collections";

// A list longer than this takes a filter field.
const FILTER_FROM = 8;

/**
 * The namespaces an answer may read besides its home one, as checkboxes in their groups
 * (`pickerGroups`), each named as the Library names it, in a list of fixed height that
 * scrolls, so a reader of hundreds of namespaces never grows the page; a filter field above
 * a list of more than FILTER_FROM names. Once `chosen` reaches `limit`, the home counted,
 * every unchecked box is disabled under the limit's line, and a checked one still clears.
 * `unreadable`: names marked as ones the reader cannot read. `before`: rows above the
 * groups (the picker's home row).
 */
export function AnswerSetChecklist({
  groups,
  mine,
  chosen,
  limit,
  onChange,
  disabled = false,
  unreadable,
  before,
}: {
  groups: readonly PickerGroup[];
  mine: readonly MyNamespaceEntry[] | null;
  chosen: readonly string[];
  limit: number;
  onChange: (name: string, checked: boolean) => void;
  disabled?: boolean;
  unreadable?: ReadonlySet<string>;
  before?: ReactNode;
}) {
  const id = useId();
  const [q, setQ] = useState("");
  // Each name's title and words, worked out once per list, not per check or keystroke.
  const { titles, labels } = useMemo(() => {
    const titles = new Map(groups.flatMap((g) => g.names).map((n) => [n, collectionTitleOf(n, null, mine)]));
    const repeated = repeatedLooks([...titles.values()]);
    const labels = new Map(
      [...titles.keys()].map((n) => {
        const named = nameLabel(n, mine, repeated);
        return [n, unreadable?.has(n) ? `${named} (${ANSWERS_TAB_UNREADABLE})` : named];
      }),
    );
    return { titles, labels };
  }, [groups, mine, unreadable]);
  const picked = new Set(chosen);
  const full = atLimit(chosen, limit);
  const shown = filtered(groups, q, titles);
  return (
    <div className="space-y-2">
      {titles.size > FILTER_FROM && (
        <TextField id={`${id}-filter`} label="Filter namespaces" value={q} onChange={setQ} />
      )}
      <div className="max-h-64 space-y-3 overflow-y-auto">
        {before}
        {shown.map((g) => (
          <fieldset key={g.label} className="m-0 min-w-0 space-y-1 border-0 p-0">
            <legend className="section-label p-0">{g.label}</legend>
            {g.names.map((n) => (
              <Checkbox
                key={n}
                label={labels.get(n)}
                checked={picked.has(n)}
                disabled={disabled || (full && !picked.has(n))}
                onCheckedChange={(c) => onChange(n, c === true)}
              />
            ))}
          </fieldset>
        ))}
        {shown.length === 0 && q.trim() && <p className="m-0 text-xs text-text-muted">No namespace matches.</p>}
      </div>
      {full && <p className="m-0 text-xs text-text-muted">{ANSWER_SET_LIMIT(limit)}</p>}
    </div>
  );
}
