/**
 * The filter row of the Library's passage search: the dates of the documents searched, the
 * tags chosen in the list, and in the mode "Words" the order, every word and an exact text.
 * The row's state is in the page's address, so a reload and a copied link keep it.
 */
import { memo, useCallback, useId, useMemo, useState } from "react";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { PassageFilters } from "../api";
import { DateRange, dayBound, dayOf } from "../components/DateRange";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import type { RefusedSearchControl } from "../lib/errorWords";
import { setViewParam } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";

/** The longest exact text `knowledge.search` takes (`contains`). */
const EXACT_MAX = 200;

/** What the row holds, as the person set it. */
export interface PassageFilterState {
  /** Local days, `YYYY-MM-DD`; "" for no bound. */
  from: string;
  to: string;
  /** Only documents that carry every tag chosen in the list. */
  allTags: boolean;
  /** The mode "Words": match the query's words, not its meaning. */
  words: boolean;
  // The three below are set in the mode "Words" and sent only there.
  recent: boolean;
  allWords: boolean;
  exact: string;
}

// The address keys (the Library's, in `VIEW_QUERY_KEYS` of lib/state.ts, so a navigation
// to the page keeps them), and the value each holds when its filter is on.
export const PASSAGE_FILTER_KEYS = {
  from: "passage_from",
  to: "passage_to",
  allTags: "passage_tags",
  words: "passage_mode",
  recent: "passage_order",
  allWords: "passage_match",
  exact: "passage_text",
} as const;
const ON = { allTags: "all", words: "words", recent: "recent", allWords: "all" } as const;

/** The row's state, read from the address; `set` changes some of it and `clear` drops it
 *  all, each in the current history entry. */
export function usePassageFilters(): {
  state: PassageFilterState;
  set: (patch: Partial<PassageFilterState>) => void;
  clear: () => void;
} {
  const [, setMoves] = useState(0);
  const from = dayOf(useUrlParam(PASSAGE_FILTER_KEYS.from));
  const to = dayOf(useUrlParam(PASSAGE_FILTER_KEYS.to));
  const allTags = useUrlParam(PASSAGE_FILTER_KEYS.allTags) === ON.allTags;
  const words = useUrlParam(PASSAGE_FILTER_KEYS.words) === ON.words;
  const recent = useUrlParam(PASSAGE_FILTER_KEYS.recent) === ON.recent;
  const allWords = useUrlParam(PASSAGE_FILTER_KEYS.allWords) === ON.allWords;
  const exact = (useUrlParam(PASSAGE_FILTER_KEYS.exact) ?? "").slice(0, EXACT_MAX);
  // One object while the address holds the same row, and one `set`: the row is drawn again
  // only when it changes, not at each step of a search.
  const state = useMemo(
    () => ({ from, to, allTags, words, recent, allWords, exact }),
    [from, to, allTags, words, recent, allWords, exact],
  );
  const set = useCallback((patch: Partial<PassageFilterState>) => {
    for (const [key, value] of Object.entries(patch)) {
      const name = key as keyof PassageFilterState;
      const text = typeof value === "string" ? value : value ? ON[name as keyof typeof ON] : "";
      setViewParam(PASSAGE_FILTER_KEYS[name], text || null);
    }
    // The address moved without a navigation: the row is drawn again from it.
    setMoves((n) => n + 1);
  }, []);
  return {
    state,
    set,
    clear: () => set({ from: "", to: "", allTags: false, words: false, recent: false, allWords: false, exact: "" }),
  };
}

/** What a search sends for the row: the days as instants, the tags when every one is asked
 *  for, and the order, every word and the exact text in the mode "Words" alone. A search
 *  at a record time is not ordered by date (`pastTime`). */
export function passageFiltersSent(state: PassageFilterState, tags: string[], pastTime: boolean): PassageFilters {
  return {
    since: dayBound(state.from),
    until: dayBound(state.to, true),
    tagsEvery: state.allTags ? tags : [],
    words: state.words,
    recent: state.words && state.recent && !pastTime,
    allWords: state.words && state.allWords,
    contains: state.words ? state.exact : "",
  };
}

const MODES = [
  { value: "both", label: "Meaning and words" },
  { value: "words", label: "Words" },
] as const;
const ORDERS = [
  { value: "relevance", label: "Most relevant" },
  { value: "recent", label: "Newest at the source" },
] as const;

/** The row. Its controls stay enabled while a search runs: a change starts the next one. */
export const PassageFilterRow = memo(function PassageFilterRow({
  state,
  set,
  tags,
  pastTime,
  refused,
}: {
  state: PassageFilterState;
  set: (patch: Partial<PassageFilterState>) => void;
  /** The tags chosen in the Library's list, as its documents store them. */
  tags: string[];
  /** The search reads at a record time, which takes no order by date. */
  pastTime: boolean;
  /** The server's words for a refusal, under the control its code names. */
  refused: { control: RefusedSearchControl; text: string } | null;
}) {
  const tagsId = useId();
  return (
    <fieldset
      aria-label="Passage filters"
      className="m-0 flex min-w-0 flex-wrap items-start gap-x-6 gap-y-3 border-0 p-0"
    >
      <DateRange
        // Named apart from the list's own range, which the page holds below the toolbar.
        label="Dates searched"
        value={{ from: state.from, to: state.to }}
        onChange={set}
        error={refused?.control === "range" ? refused.text : null}
      />
      <div className="flex min-w-0 items-center gap-2">
        <Switch
          label="All of these tags"
          checked={state.allTags && tags.length > 0}
          disabled={tags.length === 0}
          onCheckedChange={(on) => set({ allTags: on === true })}
          aria-describedby={tagsId}
          orientation="horizontal"
          dir="start"
        />
        <span id={tagsId} className="min-w-0 break-words text-xs text-text-muted">
          {tags.length ? tags.join(", ") : "Filter the list by a tag to search by it."}
        </span>
      </div>
      <ChoiceGroup
        label="Match"
        inline
        value={state.words ? "words" : "both"}
        onChange={(mode) => set({ words: mode === "words" })}
        options={MODES}
      />
      {state.words && (
        <>
          {!pastTime && (
            <ChoiceGroup
              label="Order"
              inline
              value={state.recent ? "recent" : "relevance"}
              onChange={(order) => set({ recent: order === "recent" })}
              options={ORDERS}
              error={refused?.control === "order" ? refused.text : null}
            />
          )}
          <Switch
            label="All words"
            checked={state.allWords}
            onCheckedChange={(on) => set({ allWords: on === true })}
            orientation="horizontal"
            dir="start"
          />
          <div className="w-56 max-w-full">
            <TextField
              label="Exact text"
              value={state.exact}
              maxLength={EXACT_MAX}
              onChange={(exact) => set({ exact })}
              placeholder="e.g. ERR-4012"
            />
          </div>
        </>
      )}
    </fieldset>
  );
});
