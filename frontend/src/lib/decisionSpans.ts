// What a decision label counts in, and how a refusal of one lands on its rows. A label's
// spans count Unicode code points of a turn's text, or of the whole text of a document
// with no turns, as the server's turns do; a text area's selection counts UTF-16 units, so
// an emoji before a selection would shift it by one per emoji unless converted here.

/** Characters [start, end) of a text, in code points. */
export interface CodePointSpan {
  start: number;
  end: number;
}

/** The code-point length of `text`. */
export const codePoints = (text: string): number => Array.from(text).length;

/** A text area's selection (`selectionStart`, `selectionEnd`, UTF-16 offsets into `text`)
 *  as code points, counted from `base`: the code-point start of `text` in the text the
 *  span counts in (a paragraph's start in its document), 0 for a turn's own text. */
export function codePointSpan(text: string, selectionStart: number, selectionEnd: number, base = 0): CodePointSpan {
  const from = Math.min(selectionStart, selectionEnd);
  const to = Math.max(selectionStart, selectionEnd);
  const start = base + codePoints(text.slice(0, from));
  return { start, end: start + codePoints(text.slice(from, to)) };
}

/** One paragraph of a document with no turns: its text and its code-point start in the
 *  document's text. */
export interface Paragraph {
  text: string;
  start: number;
}

/** `text` split at blank lines, each paragraph with its code-point start; a paragraph of
 *  white space alone is left out. */
export function paragraphs(text: string): Paragraph[] {
  const out: Paragraph[] = [];
  const blank = /\n[^\S\n]*\n\s*/g;
  // The UTF-16 offset read up to, and its code-point count.
  let at = 0;
  let points = 0;
  const take = (end: number) => {
    const part = text.slice(at, end);
    if (part.trim()) out.push({ text: part, start: points });
    points += codePoints(part);
    at = end;
  };
  for (let m = blank.exec(text); m !== null; m = blank.exec(text)) {
    take(m.index);
    points += codePoints(m[0]);
    at = m.index + m[0].length;
  }
  take(text.length);
  return out;
}

/** The reference a label sends for its `row`th decision (from 0): `d1` to `dn`, in row
 *  order. */
export const decisionRef = (row: number): string => `d${row + 1}`;

/** A refused label's lines, by the row they name (from 0), worded "Decision 2: …", and the
 *  lines that name no row. The server names a decision by its reference
 *  (`gold d2: characters 40-90 are outside turn 7`) or by its place in the request
 *  (`decisions[1].ref: …`). */
export function linesByRow(lines: readonly string[], rows: number): { byRow: Map<number, string[]>; other: string[] } {
  const byRow = new Map<number, string[]>();
  const other: string[] = [];
  for (const line of lines) {
    const named = /^gold d(\d+): (.*)$/s.exec(line) ?? /^decisions\[(\d+)\]\.(.*)$/s.exec(line);
    const row = named ? Number(named[1]) - (line.startsWith("gold") ? 1 : 0) : -1;
    if (!named || row < 0 || row >= rows) {
      other.push(line);
      continue;
    }
    byRow.set(row, [...(byRow.get(row) ?? []), `Decision ${row + 1}: ${named[2]}`]);
  }
  return { byRow, other };
}
