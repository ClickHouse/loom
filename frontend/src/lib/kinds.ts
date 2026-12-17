// How the dashboard words a row's kind and state: the twins of the server's
// `record_kinds` (`REASON_WORDS`, `pursuit`) and `served_label` (`set_aside_words`,
// `kind_label`), so a badge reads as the label every other read prints.
import type { Kind, KindState } from "../api/kinds";
import { dayOf } from "./upstream";

export const KINDS: readonly Kind[] = ["requirement", "hypothesis", "experiment", "decision"];

/** Whether a memory type is one of the four kinds. */
export const isKind = (memoryType?: string | null): memoryType is Kind => KINDS.includes(memoryType as Kind);

/** The words a set-aside label prints for each reason; `other` prints the note's first words
 *  instead. `tests/unit/test_reason_words_twin.py` holds this literal to the server's. */
export const REASON_WORDS: Record<string, string> = {
  priority: "priorities changed",
  constraint: "a constraint",
  scope: "out of scope",
  premise: "a premise changed",
};

/** Why a row is no longer pursued: refuted wins over set aside; "" while it is pursued. */
export type Pursuit = "refuted" | "set_aside" | "";

export function pursuit(state?: KindState | null): Pursuit {
  if (state?.kind === "hypothesis" && state.status === "refuted") return "refuted";
  return state?.set_aside ? "set_aside" : "";
}

// The next three equal the server's (`tests/unit/test_reason_words_twin.py`).
// The `kind-status-by:` value of a status its writer stated.
const WRITER = "writer";
// The longest key a refuted label prints; a longer one ends in "…".
const KEY_CHARS = 60;
// The note words a set-aside label quotes.
const NOTE_WORDS_CHARS = 40;
// What a label leaves out: parentheses, brackets, double quotes and control characters.
const LABEL_DROPS = /[()[\]"\p{C}]/gu;

// The whitespace Python's `str.split()` folds, which is not JS's `\s`: U+001C-U+001F and
// U+0085 are spaces to Python and U+FEFF is not.
const SPACE = /[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/u;
const oneLine = (text: string) => text.split(SPACE).filter(Boolean).join(" ");
const joined = (...parts: string[]) => parts.filter(Boolean).join(", ");

/** `raw` on one line without what a label leaves out, cut to `limit` characters. */
function labelText(raw: string, limit = Infinity): string {
  return [...oneLine(oneLine(raw).replace(LABEL_DROPS, ""))].slice(0, limit).join("").trimEnd();
}

/** `text` on one line, cut at the last space within `limit` characters (at `limit` when it
 *  holds none), ending in "…" when cut. */
function firstWords(text: string, limit: number): string {
  const line = [...oneLine(text)];
  if (line.length <= limit) return line.join("");
  const head = line.slice(0, limit + 1).join("");
  const space = head.lastIndexOf(" ");
  return `${(space > 0 ? head.slice(0, space) : line.slice(0, limit).join("")).trimEnd()}…`;
}

/** The set-aside label without its parentheses, `set aside: a constraint, "infra budget
 *  cut", 15 Dec`; "" when the row is not set aside, refuted or not. */
export function setAsideWords(state?: KindState | null): string {
  const aside = state?.set_aside;
  if (!aside) return "";
  const note = firstWords(labelText(aside.note ?? ""), NOTE_WORDS_CHARS);
  return `set aside: ${joined(REASON_WORDS[aside.reason] ?? "", note && `"${note}"`, dayOf(aside.on))}`.trimEnd();
}

/** The label of a row's state, `(refuted by exp:latency-run, 14 Dec)` or `(set aside:
 *  priorities changed, 14 Dec)`; "" when it is neither refuted nor set aside. */
export function kindLabel(state?: KindState | null): string {
  if (state && pursuit(state) === "refuted") {
    const by = state.status_by;
    const cut = [...labelText(by, KEY_CHARS + 1)].length > KEY_CHARS;
    // No experiment named: the status is the one its writer stated.
    const who = !by || by === WRITER ? "its writer" : `${labelText(by, KEY_CHARS)}${cut ? "…" : ""}`;
    return `(${joined(`refuted by ${who}`, dayOf(state.status_on))})`;
  }
  const words = setAsideWords(state);
  return words ? `(${words})` : "";
}
