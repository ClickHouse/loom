/**
 * The Library's facet panel, beside the passage filters: the facet fields the place's sources
 * declare (`knowledge.source.list`, from the passage panel's one read of it:
 * lib/usePlaceSources.ts), and for each counted field its values with how many readable
 * items that pass the filters hold each, as the search's `facet_counts` answers them; the
 * panel does no arithmetic of its own. A value is a toggle that filters by it. A field not
 * counted is a filter only, with a control by its declared type. The picks ride one address
 * key (lib/facetAddress.ts), so a reload and a copied link keep them, and a change searches
 * again from the first page. A pick no control shows, such as one carried from another
 * place that does not declare its field, is listed as a chip that removes it. A field
 * whose values are masked for the reader (`masked`: its class is one their access does
 * not include) shows its counts as text and takes no filter, which the server refuses: a
 * pick of it is left out of the search and listed the same way. A person field is counted
 * only when turned on, and a place that denies person grouping itself (`namespace.get`)
 * offers no person count, a masked one included. Where another namespace the search reads
 * denies it, the server refuses the counts; the panel then counts no person field for the
 * rest of the view. Either way it says where grouping is off and keeps each such field,
 * but a masked one, as a filter.
 */
import { useEffect, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type FacetFieldCounts, getNamespace, type ReadCoverageLeg } from "../api";
import { DateRange, dayOf } from "../components/DateRange";
import { Skeleton } from "../components/Skeleton";
import { Chip, LoadingSkeleton, Summary } from "../components/ui";
import { ListState } from "../components/ui/ListState";
import { REASON_WORDS } from "../lib/coverageWords";
import { ApiError } from "../lib/errors";
import { type FacetPick, readFacetPicks, setPick, togglePick, writeFacetPicks } from "../lib/facetAddress";
import type { PlaceSourcesRead } from "../lib/usePlaceSources";
import { useShowMore } from "../lib/useShowMore";

/** One facet field the sources declare, with its declared value types and whether its
 *  values are masked for the reader; absent from an older server. */
export interface DeclaredFacet {
  field: string;
  types: string[];
  masked?: boolean;
}

/** The declared fields as read: `fields` undefined from a server that declares none, and
 *  `max` null from one that counts none; `personOff` set when the place itself denies
 *  person grouping. */
export type FacetFieldsRead =
  | { status: "loading" }
  | { status: "error"; error: unknown }
  | { status: "ready"; fields: DeclaredFacet[] | undefined; max: number | null; personOff?: PersonOff };

// The values a counted field lists first; each "Show more" adds MORE_SHOWN.
const FIRST_VALUES = 10;
// The types whose values repeat across items: a field of these alone is counted at first.
// A number, datetime, duration or address lists about one value per item. A person field
// is counted only once turned on: where a namespace denies person grouping, the count is
// refused and audited as the viewer's ask.
const REPEATING = new Set(["keyword", "enum", "boolean", "version"]);
// The longest facet value the server takes.
const VALUE_CHARS_MAX = 256;
// Said when the source list answers but the fields its sources declare could not be read.
const FIELDS_UNREAD = "The facet fields these sources declare could not be read.";
// Said of the picks of fields the place does not declare, which a search leaves out.
const NOT_DECLARED = "Not applied: no source here declares these fields.";
// Said of the picks of fields whose values are masked for the reader, which a search
// leaves out.
const NOT_READABLE = "Not applied: your access here does not include these fields' class.";
// Said beside a field whose values are masked for the reader.
const MASKED_FIELD = "values masked: your access does not include this field's class";

// The declared type a namespace may deny grouping by.
const PERSON = "person";

/** What a search refused for grouping by a person facet names: the fields refused and the
 *  namespaces that deny it; null for any other error. */
export function personGroupingRefusal(e: unknown): { fields: string[]; deniedIn: string[] } | null {
  if (!(e instanceof ApiError) || e.status !== 422 || e.detail["reason"] !== "person_grouping_denied") return null;
  const names = (v: unknown) => (Array.isArray(v) ? v.filter((n): n is string => typeof n === "string") : []);
  return { fields: names(e.detail["fields"]), deniedIn: names(e.detail["denied_in"]) };
}

/** The declared fields of the place's source list and how many one search counts; an
 *  error when the list failed or answers that the fields could not be read. */
export function facetFieldsOf(read: PlaceSourcesRead): FacetFieldsRead {
  if (read.status !== "ready") return read;
  const { facet_fields: fields, facet_count_fields_max: max } = read.list;
  // The server lists the sources but could not read what they declare.
  if (fields === null) return { status: "error", error: FIELDS_UNREAD };
  return { status: "ready", fields, max: max ?? null };
}

/** Whether `namespace` itself denies person grouping; false when its setting could not be
 *  read, since the server refuses a denied count all the same. */
async function placeDenies(org: string, namespace: string, signal: AbortSignal): Promise<boolean> {
  const info = await getNamespace({ org, namespace }, { signal }).catch(() => null);
  return info?.facet_person_grouping === "deny";
}

/** The declared fields of the place's source list (`facetFieldsOf`), and whether the place
 *  denies person grouping itself, read only where a field holds people: loading until that
 *  read answers. */
export function useFacetFields(org: string, namespace: string, sources: PlaceSourcesRead): FacetFieldsRead {
  const read = useMemo(() => facetFieldsOf(sources), [sources]);
  const asks = read.status === "ready" && !!read.fields?.some((f) => f.types.includes(PERSON));
  const place = `${org}\n${namespace}`;
  const [denied, setDenied] = useState<{ place: string; denies: boolean } | null>(null);
  useEffect(() => {
    if (!asks) return;
    const ctrl = new AbortController();
    void placeDenies(org, namespace, ctrl.signal).then((denies) => {
      if (!ctrl.signal.aborted) setDenied({ place: `${org}\n${namespace}`, denies });
    });
    return () => ctrl.abort();
  }, [org, namespace, asks]);
  return useMemo(() => {
    if (read.status !== "ready" || !asks) return read;
    if (denied?.place !== place) return { status: "loading" };
    return denied.denies ? { ...read, personOff: { deniedIn: [namespace], fields: [] } } : read;
  }, [read, asks, denied, place, namespace]);
}

/** Each declared field's value types, by field, but those of a field masked for the
 *  reader: which picks a search sends, and what a range bound is read by. Null while the
 *  fields are not known: being read, unread, or from a server that declares none. */
export function facetTypes(read: FacetFieldsRead): ReadonlyMap<string, readonly string[]> | null {
  if (read.status !== "ready" || read.fields === undefined) return null;
  return new Map(read.fields.filter((f) => !f.masked).map((f) => [f.field, f.types]));
}

/** The fields counted at first: in field order, those whose declared types all repeat
 *  across items, at most `max`. A masked field, which counts as the one value `masked`,
 *  is counted only when turned on. */
export function defaultCounted(fields: readonly DeclaredFacet[], max: number): string[] {
  return fields
    .filter((f) => !f.masked && f.types.length > 0 && f.types.every((t) => REPEATING.has(t)))
    .slice(0, max)
    .map((f) => f.field);
}

/** Person grouping found off in a place: the namespaces that deny it, and the fields a
 *  search was refused for (none where the place's own setting said so). */
export interface PersonOff {
  deniedIn: string[];
  fields: string[];
}

/** Whether `facet` cannot be counted while `off` holds: a person field, or one refused. */
export const uncountable = (facet: DeclaredFacet, off: PersonOff | null): boolean =>
  !!off && (facet.types.includes(PERSON) || off.fields.includes(facet.field));

/** The fields a search counts, in the order turned on, and `toggle`, which turns one on
 *  or off. Turning one on past the most a search counts turns off the one turned on first,
 *  and `note` says so. A place that denies person grouping itself (`read.personOff`) counts
 *  no person field. `personRefused` takes a refusal of person grouping: it turns person
 *  grouping off for the rest of the place's view, `note` names the fields it stopped
 *  counting, and it answers whether that changed the fields counted; a second refusal
 *  changes nothing, so it is shown as the error it is. A new place starts from its
 *  defaults, with no note. */
export function useCountedFields(
  read: FacetFieldsRead,
  place: string,
): {
  counted: string[];
  toggle: (field: string) => void;
  note: string;
  personOff: PersonOff | null;
  personRefused: (refusal: PersonOff) => boolean;
} {
  const [chosen, setChosen] = useState<{ place: string; fields: string[] } | null>(null);
  const [said, setSaid] = useState<{ place: string; text: string } | null>(null);
  const [off, setOff] = useState<{ place: string; refusal: PersonOff } | null>(null);
  const ready = read.status === "ready" ? read : null;
  const refused = off?.place === place ? off.refusal : null;
  const personOff = refused ?? ready?.personOff ?? null;
  const note = said?.place === place ? said.text : "";
  const declared = (ready?.fields ?? []).filter((f) => !uncountable(f, personOff));
  const max = ready?.max ?? 0;
  const counted =
    max <= 0
      ? []
      : chosen?.place === place
        ? chosen.fields.filter((f) => declared.some((d) => d.field === f)).slice(-max)
        : defaultCounted(declared, max);
  const toggle = (field: string) => {
    if (counted.includes(field)) {
      setChosen({ place, fields: counted.filter((f) => f !== field) });
      setSaid(null);
      return;
    }
    const next = [...counted, field];
    const dropped = next.length > max ? next.shift() : undefined;
    setChosen({ place, fields: next });
    setSaid(
      dropped ? { place, text: `Counting ${field} instead of ${dropped}; ${max} fields are counted at once` } : null,
    );
  };
  const personRefused = (refusal: PersonOff) => {
    const kept = declared.filter((f) => !uncountable(f, refusal)).map((f) => f.field);
    const dropped = counted.filter((f) => !kept.includes(f));
    if (refused || dropped.length === 0) return false;
    setOff({ place, refusal });
    setSaid({
      place,
      text: `Person grouping is off in ${refusal.deniedIn.join(", ")}; stopped counting ${dropped.join(", ")}`,
    });
    return true;
  };
  return { counted, toggle, note, personOff, personRefused };
}

/** The filter control a field shown as a filter only takes. */
type Control = "number" | "datetime" | "text";

function controlOf(types: readonly string[]): Control {
  if (types.length !== 1) return "text";
  if (types[0] === "number" || types[0] === "duration") return "number";
  return types[0] === "datetime" ? "datetime" : "text";
}

/** The picks of `field` its filter control shows: the first value in its text box, or the
 *  first bound of each side, in its number boxes when it is a number and in its date range
 *  when it is a day. */
function controlPicks(control: Control, picks: readonly FacetPick[], field: string): FacetPick[] {
  const ops: FacetPick["op"][] = control === "text" ? ["="] : [">=", "<="];
  return ops.flatMap((op) => {
    const pick = picks.find((p) => p.field === field && p.op === op);
    return pick && shows(control, pick.value) ? [pick] : [];
  });
}

/** Whether a control of kind `control` can show `value`: a date range a day, number boxes
 *  a number, a text box any text. */
function shows(control: Control, value: string): boolean {
  if (control === "datetime") return dayOf(value) !== "";
  return control === "text" || (value.trim() !== "" && Number.isFinite(Number(value)));
}

/** How a pick that no control shows reads: a bound by its side, a value as it is. */
function pickLabel(pick: FacetPick): string {
  return pick.op === ">=" ? `from ${pick.value}` : pick.op === "<=" ? `to ${pick.value}` : pick.value;
}

/** The picks `held` that no control of the panel shows, each a chip that removes it, so
 *  every facet filter in the address stays in reach; `named` puts its field before each. */
function HeldPicks({
  label,
  held,
  picks,
  onPicks,
  named = false,
}: {
  label: string;
  held: readonly FacetPick[];
  picks: readonly FacetPick[];
  onPicks: (picks: FacetPick[]) => void;
  named?: boolean;
}) {
  if (!held.length) return null;
  return (
    <ul aria-label={label} className="m-0 flex list-none flex-wrap gap-1.5 p-0">
      {held.map((p, i) => (
        // A hand-written address may repeat a pick: the place tells two apart.
        <li key={`${i}:${p.field}:${p.op}${p.value}`} className="min-w-0">
          <Chip
            label={named ? `${p.field}: ${pickLabel(p)}` : pickLabel(p)}
            selected
            onRemove={() => onPicks(picks.filter((q) => q !== p))}
            removeLabel={`Remove ${p.field} ${pickLabel(p)}`}
          />
        </li>
      ))}
    </ul>
  );
}

/** The picks `held` a search leaves out (`facetFilters`), with `note` saying why, each a
 *  chip that removes it. */
function NotApplied({
  note,
  label,
  held,
  picks,
  onPicks,
}: {
  note: string;
  label: string;
  held: readonly FacetPick[];
  picks: readonly FacetPick[];
  onPicks: (picks: FacetPick[]) => void;
}) {
  if (!held.length) return null;
  return (
    <div className="space-y-1.5">
      <p className="text-xs text-text-muted">{note}</p>
      <HeldPicks label={label} held={held} picks={picks} onPicks={onPicks} named />
    </div>
  );
}

/** The control of a field shown as a filter only, holding the picks `shown`: From and To
 *  for a number or a duration (in seconds), the passage filters' date range for a
 *  datetime, else one text box. */
function FilterControl({
  facet,
  control,
  shown,
  picks,
  onPicks,
}: {
  facet: DeclaredFacet;
  control: Control;
  shown: readonly FacetPick[];
  picks: readonly FacetPick[];
  onPicks: (picks: FacetPick[]) => void;
}) {
  const { field, types } = facet;
  const bound = (op: FacetPick["op"]) => shown.find((p) => p.op === op)?.value ?? "";
  if (control === "datetime")
    return (
      <DateRange
        label={field}
        value={{ from: bound(">="), to: bound("<=") }}
        onChange={({ from, to }) => onPicks(setPick(setPick(picks, field, ">=", from), field, "<=", to))}
      />
    );
  if (control === "number")
    return (
      <fieldset aria-label={field} className="m-0 flex min-w-0 flex-wrap items-end gap-2 border-0 p-0">
        <div className="w-32">
          <NumberField
            label={`${field} from${types[0] === "duration" ? " (seconds)" : ""}`}
            value={bound(">=")}
            onChange={(v) => onPicks(setPick(picks, field, ">=", String(v ?? "").trim()))}
          />
        </div>
        <div className="w-32">
          <NumberField
            label={`${field} to${types[0] === "duration" ? " (seconds)" : ""}`}
            value={bound("<=")}
            onChange={(v) => onPicks(setPick(picks, field, "<=", String(v ?? "").trim()))}
          />
        </div>
      </fieldset>
    );
  return (
    <div className="w-56 max-w-full">
      <TextField
        label={`Filter by ${field}`}
        value={bound("=")}
        maxLength={VALUE_CHARS_MAX}
        onChange={(value) => onPicks(setPick(picks, field, "=", value.trim() ? value : ""))}
      />
    </div>
  );
}

/** A field shown as a filter only: its control by type, its Count toggle when the server
 *  counts (`onCount`), and the picks of the field its control does not show, such as a
 *  value of a number field or a second value of a text one, each removable. A masked
 *  field takes no control, and its picks are listed with those the search leaves out. */
function FilterField({
  facet,
  picks,
  onPicks,
  searching,
  onCount,
}: {
  facet: DeclaredFacet;
  picks: readonly FacetPick[];
  onPicks: (picks: FacetPick[]) => void;
  searching: boolean;
  onCount: (() => void) | null;
}) {
  const { field } = facet;
  if (facet.masked)
    return (
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-sm">{field}</span>
        <span className="text-xs text-text-muted">{MASKED_FIELD}</span>
        {onCount && <CountToggle field={field} on={false} disabled={searching} onToggle={onCount} />}
      </div>
    );
  const control = controlOf(facet.types);
  const shown = controlPicks(control, picks, field);
  const held = picks.filter((p) => p.field === field && !shown.includes(p));
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-end gap-2">
        <FilterControl facet={facet} control={control} shown={shown} picks={picks} onPicks={onPicks} />
        {onCount && <CountToggle field={field} on={false} disabled={searching} onToggle={onCount} />}
      </div>
      <HeldPicks label={`Other filters on ${field}`} held={held} picks={picks} onPicks={onPicks} />
    </div>
  );
}

/** The Count toggle of a field. */
function CountToggle({
  field,
  on,
  disabled,
  onToggle,
}: {
  field: string;
  on: boolean;
  disabled: boolean;
  onToggle: () => void;
}) {
  return (
    <Button
      type="secondary"
      htmlType="button"
      aria-pressed={on}
      aria-label={`Count ${field}`}
      className="tune-toggle"
      disabled={disabled}
      onClick={onToggle}
    >
      Count
    </Button>
  );
}

const valueKey = (v: { value: string }) => v.value;
const valueRows = (list: HTMLUListElement | null): Array<[string, HTMLElement]> =>
  Array.from(list?.querySelectorAll<HTMLElement>("[data-facet-value] button") ?? [], (el) => [
    el.closest<HTMLElement>("[data-facet-value]")?.dataset.facetValue ?? "",
    el,
  ]);

/** A counted field: its values with their counts, ten at first, then the value counts not
 *  listed and the items with no value, as the answer gives them. A pick of the field that
 *  no shown value is (a bound, or a value typed while the field was not counted) is listed
 *  with a control that removes it, so every filter on the field stays in view. A masked
 *  field's values are text, as no filter on it is taken. */
function CountedField({
  facet,
  counts,
  loading,
  picks,
  onPicks,
  onCount,
}: {
  facet: DeclaredFacet;
  counts: FacetFieldCounts | undefined;
  loading: boolean;
  picks: readonly FacetPick[];
  onPicks: (picks: FacetPick[]) => void;
  onCount: () => void;
}) {
  const { field, types, masked } = facet;
  const more = useShowMore(counts?.values ?? [], FIRST_VALUES, { key: valueKey, rows: valueRows });
  const picked = new Set(picks.filter((p) => p.field === field && p.op === "=").map((p) => p.value));
  const listed = new Set(more.shown.map((v) => v.value));
  // A masked field's picks are listed with those the search leaves out.
  const held = masked ? [] : picks.filter((p) => p.field === field && !(p.op === "=" && listed.has(p.value)));
  return (
    <fieldset aria-label={field} className="m-0 min-w-0 space-y-1.5 border-0 p-0">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-sm">{field}</span>
        {types.length > 1 && <span className="text-xs text-text-muted">mixed types: {types.join(", ")}</span>}
        {masked && <span className="text-xs text-text-muted">{MASKED_FIELD}</span>}
        <CountToggle field={field} on disabled={loading} onToggle={onCount} />
      </div>
      {loading ? (
        <LoadingSkeleton label={`Counting ${field}`}>
          <Skeleton className="h-6 w-64 max-w-full" />
        </LoadingSkeleton>
      ) : (
        counts && (
          <>
            <ul ref={more.list} aria-label={`Values of ${field}`} className="m-0 flex list-none flex-wrap gap-1.5 p-0">
              {more.shown.map((v) => (
                <li key={v.value} data-facet-value={v.value} className="min-w-0">
                  {masked ? (
                    <Chip label={v.value} count={v.count} ariaLabel={`${v.value}, ${v.count}`} />
                  ) : (
                    <Chip
                      label={v.value}
                      count={v.count}
                      selected={picked.has(v.value)}
                      onClick={() => onPicks(togglePick(picks, field, v.value))}
                    />
                  )}
                </li>
              ))}
            </ul>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
              {more.moreLabel && (
                <Button type="empty" htmlType="button" onClick={more.showMore}>
                  {more.moreLabel}
                </Button>
              )}
              {counts.other_count > 0 && <span>Other {counts.other_count}</span>}
              {counts.missing > 0 && <span>No value {counts.missing}</span>}
            </div>
          </>
        )
      )}
      <HeldPicks label={`Other filters on ${field}`} held={held} picks={picks} onPicks={onPicks} />
    </fieldset>
  );
}

/** The panel. `counts` and `leg` are of the answer on screen; `searching` while the next
 *  answer is read. */
export function LibraryFacets({
  read,
  onRetryRead,
  counted,
  onToggleCount,
  note,
  picksText,
  onPicksText,
  counts,
  leg,
  searching,
  onRetry,
  personOff,
}: {
  read: FacetFieldsRead;
  onRetryRead: () => void;
  counted: string[];
  onToggleCount: (field: string) => void;
  /** Said when turning a field on turned another off, or a refusal of person grouping
   *  stopped a count. */
  note: string;
  /** The facet picks as the address writes them. */
  picksText: string;
  onPicksText: (text: string) => void;
  counts: Record<string, FacetFieldCounts> | null;
  /** The answer's `facet_counts` coverage leg: present when the counts left items out or
   *  could not be read. */
  leg: ReadCoverageLeg | null;
  searching: boolean;
  /** Runs the search again. */
  onRetry: () => void;
  /** Person grouping is off where the search reads: its fields are filters only. */
  personOff: PersonOff | null;
}) {
  // Nothing until the fields are known: most places declare none.
  if (read.status === "loading") return null;
  const picks = readFacetPicks(picksText);
  const setPicks = (next: FacetPick[]) => onPicksText(writeFacetPicks(next));
  if (read.status === "error" || read.fields === undefined) {
    // No field is known, so no control shows a pick: each is sent as it is, and listed.
    const held = <HeldPicks label="Facet filters" held={picks} picks={picks} onPicks={setPicks} named />;
    if (read.status !== "error") return held;
    return (
      <div className="space-y-2">
        <ListState kind="error" things="facets" error={read.error} onRetry={onRetryRead} />
        {held}
      </div>
    );
  }
  const declared = read.fields;
  const byField = new Map(declared.map((f) => [f.field, f]));
  // The search leaves these out (`facetFilters`): the server would refuse it for them.
  const notHere = (
    <>
      <NotApplied
        note={NOT_DECLARED}
        label="Filters not applied here"
        held={picks.filter((p) => !byField.has(p.field))}
        picks={picks}
        onPicks={setPicks}
      />
      <NotApplied
        note={NOT_READABLE}
        label="Filters on masked fields"
        held={picks.filter((p) => byField.get(p.field)?.masked)}
        picks={picks}
        onPicks={setPicks}
      />
    </>
  );
  if (declared.length === 0)
    return (
      <div className="space-y-2">
        <p className="text-xs text-text-muted">No facets declared here</p>
        {notHere}
      </div>
    );
  const shown = counted.flatMap((f) => byField.get(f) ?? []);
  const others = declared.filter((f) => !counted.includes(f.field));
  const counting = read.max !== null && read.max > 0;
  const reason = leg?.reason ? REASON_WORDS[leg.reason] : undefined;
  return (
    <section aria-label="Facets" className="space-y-3">
      {leg?.state === "unavailable" && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span>Counts could not be read</span>
          <Button type="secondary" htmlType="button" onClick={onRetry}>
            Retry
          </Button>
        </div>
      )}
      {leg?.state === "partial" && (
        <p className="text-xs text-text-muted">
          {reason ? `Counts leave out some items (${reason})` : "Counts leave out some items."}
        </p>
      )}
      {notHere}
      {personOff && (
        <p className="text-xs text-text-muted">{`Person grouping is off in ${personOff.deniedIn.join(", ")}`}</p>
      )}
      {/* In the page from the start, so the swap of a counted field is announced. */}
      <p role="status" aria-live="polite" className="text-xs text-text-muted">
        {note}
      </p>
      {shown.map((facet) => (
        <CountedField
          key={facet.field}
          facet={facet}
          counts={counts?.[facet.field]}
          loading={searching}
          picks={picks}
          onPicks={setPicks}
          onCount={() => onToggleCount(facet.field)}
        />
      ))}
      {others.length > 0 && (
        <details>
          <Summary className="text-sm">More fields</Summary>
          <div className="mt-2 space-y-3">
            {others.map((facet) => (
              <FilterField
                key={facet.field}
                facet={facet}
                picks={picks}
                onPicks={setPicks}
                searching={searching}
                onCount={counting && !uncountable(facet, personOff) ? () => onToggleCount(facet.field) : null}
              />
            ))}
          </div>
        </details>
      )}
    </section>
  );
}
