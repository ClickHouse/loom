import { useId, useMemo, useState, type ReactNode } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { atLimit, filtered, nameLabel, shownNames, type PickerGroup } from "../lib/answerSet";
import {
  ANSWER_SET_FILTER,
  ANSWER_SET_LIMIT,
  ANSWER_SET_MORE,
  ANSWER_SET_NO_MATCH,
  ANSWERS_TAB_NOT_LISTED,
  type HomeKind,
} from "../lib/answerSetWords";
import { repeatedLooks } from "../lib/collections";

// A list longer than this takes a filter field.
const FILTER_FROM = 8;
// The unchecked names a group mounts at most: each is a box mounted on every open and
// re-rendered on every keystroke, and the filter reaches the rest.
const SHOWN_PER_GROUP = 100;

/**
 * The namespaces an answer may read besides its home one, as checkboxes in their groups
 * (`pickerGroups`), each named by its title (`titles`, from `titlesOf`) as the Library names
 * it, in a list of fixed height that scrolls, so a reader of hundreds of namespaces never
 * grows the page, with 4 px of room inside it for a checkbox's focus ring; a filter field
 * above a list of more than FILTER_FROM names, and in each group the checked names and the
 * first SHOWN_PER_GROUP others, with how many more the filter reaches. Once `chosen` reaches
 * `limit`, the home counted, every unchecked box is disabled under the limit's line, which
 * names the home by its `kind`, and a checked one still clears. `unlisted`: names marked as
 * not among the reader's namespaces. `before`: rows above the groups (the picker's home row).
 */
export function AnswerSetChecklist({
  groups,
  titles,
  chosen,
  limit,
  kind,
  onChange,
  disabled = false,
  unlisted,
  before,
}: {
  groups: readonly PickerGroup[];
  titles: ReadonlyMap<string, string>;
  chosen: readonly string[];
  limit: number;
  kind: HomeKind;
  onChange: (name: string, checked: boolean) => void;
  disabled?: boolean;
  unlisted?: ReadonlySet<string>;
  before?: ReactNode;
}) {
  const id = useId();
  const [q, setQ] = useState("");
  // Each name's words, worked out once per list, not per check or keystroke.
  const labels = useMemo(() => {
    const names = groups.flatMap((g) => g.names);
    const repeated = repeatedLooks(names.map((n) => titles.get(n) ?? n));
    return new Map(
      names.map((n) => {
        const named = nameLabel(n, titles, repeated);
        return [n, unlisted?.has(n) ? `${named} (${ANSWERS_TAB_NOT_LISTED})` : named];
      }),
    );
  }, [groups, titles, unlisted]);
  const picked = new Set(chosen);
  const full = atLimit(chosen, limit);
  const shown = filtered(groups, q, titles);
  return (
    <div className="space-y-2">
      {labels.size > FILTER_FROM && (
        <TextField id={`${id}-filter`} label={ANSWER_SET_FILTER} value={q} onChange={setQ} />
      )}
      <div className="max-h-64 space-y-3 overflow-y-auto p-1">
        {before}
        {shown.map((g) => {
          const { names, more } = shownNames(g.names, picked, SHOWN_PER_GROUP);
          return (
            <fieldset key={g.label} className="m-0 min-w-0 space-y-1 border-0 p-0">
              <legend className="section-label p-0">{g.label}</legend>
              {names.map((n) => (
                <Checkbox
                  key={n}
                  label={labels.get(n)}
                  checked={picked.has(n)}
                  disabled={disabled || (full && !picked.has(n))}
                  onCheckedChange={(c) => onChange(n, c === true)}
                />
              ))}
              {more > 0 && <p className="m-0 text-xs text-text-muted">{ANSWER_SET_MORE(more)}</p>}
            </fieldset>
          );
        })}
        {shown.length === 0 && q.trim() && <p className="m-0 text-xs text-text-muted">{ANSWER_SET_NO_MATCH}</p>}
      </div>
      {full && <p className="m-0 text-xs text-text-muted">{ANSWER_SET_LIMIT(limit, kind)}</p>}
    </div>
  );
}
