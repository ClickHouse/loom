/**
 * The filter row of the Library's passage search: the dates of the documents searched and
 * which date they compare, the tags chosen in the list, the folder their addresses start
 * with, the sources that wrote them, the mode, the order, every word and an exact text,
 * whole or not. The row's state, and the facet filters picked beside it
 * (LibraryFacets.tsx), are in the page's address, so a reload and a copied link keep them.
 */
import { memo, useCallback, useEffect, useId, useMemo, useState } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { Identity, PassageFilters } from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { DateRange, dayBound, dayOf } from "../components/DateRange";
import { Skeleton } from "../components/Skeleton";
import { BusyButton } from "../components/ui/BusyButton";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { LoadingSkeleton } from "../components/ui/Loading";
import { type RefusedSearchControl, errorLine } from "../lib/errorWords";
import { facetFilters, readFacetPicks } from "../lib/facetAddress";
import { FOLDER_LABEL, FOLDER_PLACEHOLDER } from "../lib/passageWords";
import { setViewParam } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";

/** The longest exact text `knowledge.search` takes (`contains`). */
const EXACT_MAX = 200;
/** The longest address prefix `knowledge.search` takes (one entry of `uri_prefix`). */
const FOLDER_MAX = 1024;
/** The most source names the row picks: the default of `search_sources_max`, which no read
 *  serves. Where an admin lowered it, the server refuses a longer pick and the search shows
 *  that refusal; where one raised it, the row still stops here. */
export const SOURCES_MAX = 32;

/** What `passage_date` holds: "" for each document's own kind of date. */
export type DateBasis = "" | "modified" | "created";
const DATE_BASES: readonly DateBasis[] = ["modified", "created"];

/** The date basis an address value holds; "" for none or one this page does not know. */
function dateOf(value: string | null): DateBasis {
  return DATE_BASES.find((basis) => basis === value) ?? "";
}

/** What the row holds, as the person set it. */
export interface PassageFilterState {
  /** Local days, `YYYY-MM-DD`; "" for no bound. */
  from: string;
  to: string;
  /** Only documents that carry every tag chosen in the list. */
  allTags: boolean;
  /** The date the days compare: "" each document's own kind (a meeting's start, else its
   *  last change), or every document's last change or creation at its source. */
  date: DateBasis;
  /** The mode "Words": match the query's words, not its meaning. */
  words: boolean;
  /** Newest first by the document's date, in either mode. */
  recent: boolean;
  allWords: boolean;
  exact: string;
  /** The exact text matches only as a whole identifier. */
  whole: boolean;
  /** Only documents whose address starts with this text. */
  folder: string;
  /** Only documents these sources wrote, by name. */
  sources: string[];
  /** The facet filters picked, as the address writes them (lib/facetAddress.ts). */
  facets: string;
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
  whole: "passage_whole",
  folder: "passage_folder",
  // Names joined by commas: a source name holds none.
  sources: "passage_source",
  date: "passage_date",
  facets: "passage_facets",
} as const;
const ON = {
  allTags: "all",
  words: "words",
  recent: "recent",
  allWords: "all",
  whole: "whole",
} as const;

/** The source names an address value holds, each once, at most SOURCES_MAX. */
function namesOf(value: string | null): string[] {
  const names = (value ?? "")
    .split(",")
    .map((n) => n.trim())
    .filter(Boolean);
  return [...new Set(names)].slice(0, SOURCES_MAX);
}

/** The address value `set` stores for filter `name` at `value`: the source names as the
 *  address holds them, a text as typed, a switch's value when it is on; "" drops the key. */
function addressValue(
  name: keyof PassageFilterState,
  value: PassageFilterState[keyof PassageFilterState] | undefined,
): string {
  if (Array.isArray(value)) return namesOf(value.join(",")).join(",");
  if (typeof value === "string") return value;
  return value ? ON[name as keyof typeof ON] : "";
}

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
  const whole = useUrlParam(PASSAGE_FILTER_KEYS.whole) === ON.whole;
  const folder = (useUrlParam(PASSAGE_FILTER_KEYS.folder) ?? "").slice(0, FOLDER_MAX);
  const sourcesValue = useUrlParam(PASSAGE_FILTER_KEYS.sources);
  const sources = useMemo(() => namesOf(sourcesValue), [sourcesValue]);
  const date = dateOf(useUrlParam(PASSAGE_FILTER_KEYS.date));
  const facets = useUrlParam(PASSAGE_FILTER_KEYS.facets) ?? "";
  // One object while the address holds the same row, and one `set`: the row is drawn again
  // only when it changes, not at each step of a search.
  const state = useMemo(
    () => ({ from, to, date, allTags, words, recent, allWords, exact, whole, folder, sources, facets }),
    [from, to, date, allTags, words, recent, allWords, exact, whole, folder, sources, facets],
  );
  const set = useCallback((patch: Partial<PassageFilterState>) => {
    for (const [key, value] of Object.entries(patch)) {
      const name = key as keyof PassageFilterState;
      setViewParam(PASSAGE_FILTER_KEYS[name], addressValue(name, value) || null);
    }
    // The address moved without a navigation: the row is drawn again from it.
    setMoves((n) => n + 1);
  }, []);
  return {
    state,
    set,
    clear: () =>
      set({
        from: "",
        to: "",
        date: "",
        allTags: false,
        words: false,
        recent: false,
        allWords: false,
        exact: "",
        whole: false,
        folder: "",
        sources: [],
        facets: "",
      }),
  };
}

/** What a search sends for the row: the days as instants and, with a day set, the date
 *  they compare; the tags when every one is asked for; the folder as typed without the
 *  spaces around it; the sources; the mode, the order, every word and the exact text, whole
 *  only with a text; then the facet filters picked on the fields the place declares, read
 *  by their declared types (null while those are not known: `facetFilters`), and the
 *  fields counted. A search at a record time (`pastTime`) is sent no order by date,
 *  source, date basis or facet: it refuses the order, a source, the creation date and a
 *  facet. */
export function passageFiltersSent(
  state: PassageFilterState,
  tags: string[],
  pastTime: boolean,
  facets: { counted: string[]; types: ReadonlyMap<string, readonly string[]> | null } = { counted: [], types: null },
): PassageFilters {
  const since = dayBound(state.from);
  const until = dayBound(state.to, true);
  return {
    since,
    until,
    // The date compared narrows nothing without a day.
    date: (since || until) && !pastTime ? state.date || undefined : undefined,
    tagsEvery: state.allTags ? tags : [],
    words: state.words,
    recent: state.recent && !pastTime,
    allWords: state.allWords,
    contains: state.exact,
    whole: state.whole && !!state.exact,
    folder: state.folder.trim(),
    sources: pastTime ? [] : state.sources,
    facets: pastTime ? {} : facetFilters(readFacetPicks(state.facets), facets.types),
    facetCounts: pastTime ? [] : facets.counted,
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
// The server orders by date through the words of the query alone, in either mode.
const ORDER_NOTE = "Newest first matches by words only.";
// Default sends no date: the server compares each document's own kind of date.
const DATES_BY = [
  { value: "default", label: "Default", hint: "Meetings by their start, everything else by its last change" },
  { value: "modified", label: "Modified" },
  { value: "created", label: "Created" },
] as const;
const WHOLE_HELP = "Match x-ab-12 but not x-ab-123";
const WHOLE_UNUSED = "Applies to Exact text: type a value to use it.";
const NO_SOURCES = "No sources you can read";

/** The sources of the place searched, each a checkbox; read once per place. A name in the
 *  address the list does not hold stays listed and checked, so it can be cleared. */
function SourcePicker({
  place,
  picked,
  onChange,
}: {
  place: Pick<Identity, "org" | "namespace">;
  picked: string[];
  onChange: (sources: string[]) => void;
}) {
  const { org, namespace } = place;
  // The place a read was made for: a list read for another place never shows under this one.
  const key = `${org}\n${namespace}`;
  const [read, setRead] = useState<{ key: string; names?: string[]; error?: string } | null>(null);
  // Bumped by Retry, which stays on screen, busy, until the read lands.
  const [attempt, setAttempt] = useState(0);
  const [retrying, setRetrying] = useState(false);
  useEffect(() => {
    const ctl = new AbortController();
    const land = (next: { key: string; names?: string[]; error?: string }) => {
      if (ctl.signal.aborted) return;
      setRead(next);
      setRetrying(false);
    };
    listKnowledgeSources({ org, namespace }, { signal: ctl.signal }).then(
      (list) => land({ key, names: [...new Set(list.sources.map((s) => s.name))].sort() }),
      (e: unknown) => land({ key, error: errorLine(e, { read: true }) }),
    );
    return () => ctl.abort();
  }, [org, namespace, attempt]);
  const legendId = useId();
  const fullId = useId();
  const shown = read?.key === key ? read : null;
  const listed = shown?.names ?? [];
  const names = [...listed, ...picked.filter((n) => !listed.includes(n))];
  const full = picked.length >= SOURCES_MAX;
  const empty = !!shown?.names && names.length === 0;
  return (
    <fieldset className="m-0 min-w-0 border-0 p-0" aria-labelledby={legendId} disabled={empty}>
      <legend id={legendId} className="mb-1.5 block p-0 text-xs font-medium text-text-muted">
        Source
      </legend>
      {!shown && (
        <LoadingSkeleton label="Loading sources">
          <Skeleton className="h-4 w-40" />
        </LoadingSkeleton>
      )}
      {shown?.error && (
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-xs text-danger">{shown.error}</p>
          <BusyButton
            type="secondary"
            htmlType="button"
            busy={retrying}
            onClick={() => {
              setRetrying(true);
              setAttempt((n) => n + 1);
            }}
          >
            Retry
          </BusyButton>
        </div>
      )}
      {empty && <p className="text-xs text-text-muted">{NO_SOURCES}</p>}
      {names.length > 0 && (
        <div className="flex flex-wrap gap-x-4 gap-y-2">
          {names.map((name) => {
            const on = picked.includes(name);
            return (
              <Checkbox
                key={name}
                label={name}
                checked={on}
                disabled={full && !on}
                aria-describedby={full && !on ? fullId : undefined}
                onCheckedChange={() => onChange(on ? picked.filter((n) => n !== name) : [...picked, name])}
              />
            );
          })}
        </div>
      )}
      {full && (
        <p id={fullId} className="mt-1.5 text-xs text-text-muted">
          {`At most ${SOURCES_MAX}`}
        </p>
      )}
    </fieldset>
  );
}

/** The row. Its controls stay enabled while a search runs: a change starts the next one. */
export const PassageFilterRow = memo(function PassageFilterRow({
  place,
  state,
  set,
  tags,
  pastTime,
  refused,
}: {
  /** The place searched, whose sources the Source choice lists. */
  place: Pick<Identity, "org" | "namespace">;
  state: PassageFilterState;
  set: (patch: Partial<PassageFilterState>) => void;
  /** The tags chosen in the Library's list, as its documents store them. */
  tags: string[];
  /** The search reads at a record time, which takes no order by date, source or
   *  creation date: the row offers none of them, nor a date basis. */
  pastTime: boolean;
  /** The server's words for a refusal, under the control its code names. */
  refused: { control: RefusedSearchControl; text: string } | null;
}) {
  const tagsId = useId();
  const wholeHelpId = useId();
  const wholeUnusedId = useId();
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
      {!pastTime && (
        <ChoiceGroup
          label="Dates by"
          inline
          value={state.date || "default"}
          onChange={(basis) => set({ date: basis === "default" ? "" : basis })}
          options={DATES_BY}
        />
      )}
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
      <div className="w-56 max-w-full">
        <TextField
          label={FOLDER_LABEL}
          value={state.folder}
          maxLength={FOLDER_MAX}
          placeholder={FOLDER_PLACEHOLDER}
          onChange={(folder) => set({ folder })}
        />
      </div>
      <ChoiceGroup
        label="Match"
        inline
        value={state.words ? "words" : "both"}
        onChange={(mode) => set({ words: mode === "words" })}
        options={MODES}
      />
      {!pastTime && (
        <ChoiceGroup
          label="Order"
          inline
          value={state.recent ? "recent" : "relevance"}
          onChange={(order) => set({ recent: order === "recent" })}
          options={ORDERS}
          error={refused?.control === "order" ? refused.text : null}
          description={ORDER_NOTE}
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
      <div className="min-w-0">
        <Checkbox
          label="Whole identifier"
          checked={state.whole}
          onCheckedChange={(on) => set({ whole: on === true })}
          aria-describedby={state.exact ? wholeHelpId : `${wholeHelpId} ${wholeUnusedId}`}
        />
        <p id={wholeHelpId} className="mt-1 text-xs text-text-muted">
          {WHOLE_HELP}
        </p>
        {!state.exact && (
          <p id={wholeUnusedId} className="text-xs text-text-muted">
            {WHOLE_UNUSED}
          </p>
        )}
      </div>
      {!pastTime && <SourcePicker place={place} picked={state.sources} onChange={(sources) => set({ sources })} />}
    </fieldset>
  );
});
