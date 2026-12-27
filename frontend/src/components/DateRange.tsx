import { useId } from "react";
import { parseChTime } from "../lib/chTime";

/** Two local days, each `YYYY-MM-DD` or "" for no bound. */
export interface DayRange {
  from: string;
  to: string;
}

const DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

/** `text` when it names a day, else "": what a page reads from its address. */
export function dayOf(text: string | null): string {
  return text && dayBound(text) ? text : "";
}

/** The instant a local day starts, or with `end` its last millisecond, as ISO 8601 in UTC:
 *  the bound a read sends for it. "" for no day. */
export function dayBound(day: string, end = false): string {
  const m = DAY.exec(day);
  if (!m) return "";
  const [year, month, date] = [Number(m[1]), Number(m[2]) - 1, Number(m[3])];
  const at = end ? new Date(year, month, date, 23, 59, 59, 999) : new Date(year, month, date);
  return Number.isNaN(at.getTime()) ? "" : at.toISOString();
}

/** The local day an instant falls on, as `YYYY-MM-DD`, so `dayAt(dayBound(day))` is `day`
 *  unless `dayBound` read another day (a year below 100 as one of the 1900s). "" for a
 *  text that is no time. */
export function dayAt(time: string): string {
  const at = parseChTime(time);
  if (!at) return "";
  const two = (n: number) => String(n).padStart(2, "0");
  return `${String(at.getFullYear()).padStart(4, "0")}-${two(at.getMonth() + 1)}-${two(at.getDate())}`;
}

/** A date range as two native date fields (Click UI's `DatePicker` takes no label). A hint
 *  and a refusal of the range show under them, in that order, and are each field's
 *  description. */
export function DateRange({
  label,
  legend = false,
  value,
  onChange,
  hint,
  error = null,
  disabled = false,
}: {
  /** The pair's name: a page may hold more than one range. */
  label: string;
  /** The name shows above the fields, as in a form whose other groups show theirs. */
  legend?: boolean;
  value: DayRange;
  onChange: (next: DayRange) => void;
  /** What the range takes, such as what an empty field stands for. */
  hint?: string;
  error?: string | null;
  /** Both fields read-only, as while what the range names is being read. */
  disabled?: boolean;
}) {
  const id = useId();
  const describedBy = [hint && `${id}hint`, error && `${id}error`].filter(Boolean).join(" ");
  const field = (key: keyof DayRange, text: string) => (
    <label className="flex items-center gap-1.5 text-sm">
      <span className="text-text-muted">{text}</span>
      <input
        type="date"
        value={value[key]}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy || undefined}
        onChange={(e) => onChange({ ...value, [key]: e.target.value })}
      />
    </label>
  );
  return (
    <fieldset aria-label={legend ? undefined : label} disabled={disabled} className="m-0 min-w-0 border-0 p-0">
      {legend && <legend className="mb-2 p-0 text-sm font-semibold">{label}</legend>}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {field("from", "From")}
        {field("to", "To")}
      </div>
      {hint && (
        <p id={`${id}hint`} className="mt-1 text-xs text-text-muted">
          {hint}
        </p>
      )}
      {error && (
        <p id={`${id}error`} role="alert" className="mt-1 text-xs text-danger">
          {error}
        </p>
      )}
    </fieldset>
  );
}
