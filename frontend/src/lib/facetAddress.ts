/**
 * The Library's facet filters in one address key: `<field>:<value>` pairs joined by commas,
 * each value written with `encodeURIComponent`, so a value holding a comma or a colon
 * survives. A range bound is written `<field>:>=<v>` or `<field>:<=<v>`: the encoding turns
 * `<`, `>` and `=` into escapes, so a raw `>=` or `<=` after the colon marks a bound and is
 * never a value's text. A datetime bound is written as its day, `YYYY-MM-DD`.
 */
import type { FacetFilter } from "../api";
import { dayBound } from "../components/DateRange";

/** One pick: a value of a field, or one bound of its range. */
export interface FacetPick {
  field: string;
  op: "=" | ">=" | "<=";
  value: string;
}

// A field name as the server takes it (`FIELD_PATTERN`): it holds no colon or comma.
const FIELD = /^[a-z][a-z0-9_]{0,63}$/;
const DAY = /^\d{4}-\d{2}-\d{2}$/;

function decoded(text: string): string | null {
  try {
    return decodeURIComponent(text);
  } catch {
    return null;
  }
}

/** The picks the address text holds, in order; a malformed pair is skipped. */
export function readFacetPicks(text: string | null): FacetPick[] {
  const out: FacetPick[] = [];
  for (const pair of (text ?? "").split(",")) {
    const at = pair.indexOf(":");
    const field = pair.slice(0, at);
    if (at < 0 || !FIELD.test(field)) continue;
    const rest = pair.slice(at + 1);
    const op = rest.startsWith(">=") ? ">=" : rest.startsWith("<=") ? "<=" : "=";
    const value = decoded(op === "=" ? rest : rest.slice(2));
    if (value) out.push({ field, op, value });
  }
  return out;
}

/** The address text of `picks`, "" for none. */
export function writeFacetPicks(picks: readonly FacetPick[]): string {
  return picks.map((p) => `${p.field}:${p.op === "=" ? "" : p.op}${encodeURIComponent(p.value)}`).join(",");
}

/** `picks` without `field`'s picks of the other kind than `op`. A search sends a field's
 *  values or its range, never both, so a field holds picks of one kind: a value added
 *  drops the field's bounds, and a bound set drops its values. */
function keepKind(picks: readonly FacetPick[], field: string, op: FacetPick["op"]): FacetPick[] {
  return picks.filter((p) => p.field !== field || (p.op === "=") === (op === "="));
}

/** `picks` with the value of `field` added in place of its bounds, or taken out when
 *  picked already. */
export function togglePick(picks: readonly FacetPick[], field: string, value: string): FacetPick[] {
  const held = picks.some((p) => p.field === field && p.op === "=" && p.value === value);
  return held
    ? picks.filter((p) => !(p.field === field && p.op === "=" && p.value === value))
    : [...keepKind(picks, field, "="), { field, op: "=", value }];
}

/** `picks` with `field`'s picks of kind `op` replaced by `value`, which also drops the
 *  field's picks of the other kind, or dropped for "". */
export function setPick(picks: readonly FacetPick[], field: string, op: FacetPick["op"], value: string): FacetPick[] {
  const kept = picks.filter((p) => !(p.field === field && p.op === op));
  return value ? [...keepKind(kept, field, op), { field, op, value }] : kept;
}

// The declared types whose range bound is sent as a number.
const NUMERIC = new Set(["number", "duration"]);

/** What a bound of a field declared as `types` sends: the start of a day (with `end`, its
 *  last millisecond) for a day, a number for a number or duration field's number, else the
 *  text as written, which the server reads as the field's type (`26.10` stays a version). */
function boundSent(value: string, end: boolean, types: readonly string[]): string | number {
  if (DAY.test(value)) return dayBound(value, end) || value;
  const n = Number(value);
  const numeric = types.length > 0 && types.every((t) => NUMERIC.has(t));
  return numeric && value.trim() !== "" && Number.isFinite(n) ? n : value;
}

/** The `facets` a search sends for `picks`: each field's values without the spaces around
 *  them, which a typed value keeps in the address while it is typed, or its range when it
 *  has a bound, read by the field's declared types. With the place's declared fields known
 *  (`types`), a pick of a field it does not declare is left out: the server would refuse
 *  the whole search for it (`unknown_facet`), and the facet panel lists it to remove. While
 *  they are not known (null), every pick is sent, a bound as its text. */
export function facetFilters(
  picks: readonly FacetPick[],
  types: ReadonlyMap<string, readonly string[]> | null = null,
): Record<string, FacetFilter> {
  // By field in a map: a field such as `constructor` is no key of a plain object's own.
  const out = new Map<string, FacetFilter>();
  for (const p of picks) {
    const declared = types ? types.get(p.field) : [];
    if (declared === undefined) continue;
    const held = out.get(p.field);
    if (p.op === "=") {
      const value = p.value.trim();
      if (!value) continue;
      if (held === undefined) out.set(p.field, [value]);
      else if (Array.isArray(held)) held.push(value);
    } else {
      const range = held === undefined || Array.isArray(held) ? {} : held;
      const sent = boundSent(p.value, p.op === "<=", declared);
      out.set(p.field, { ...range, [p.op === ">=" ? "gte" : "lte"]: sent });
    }
  }
  return Object.fromEntries(out);
}
