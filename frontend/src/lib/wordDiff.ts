import { type DiffLine, pieceDiff } from "./lineDiff";

/** A stretch of one side's text: `changed` when the other side does not hold it there. */
export interface WordRun {
  changed: boolean;
  text: string;
}

/** The longest text, in characters, whose changed words are marked. */
export const MAX_CHARS = 20_000;

/** Both texts cut where a word changed; null when either is over `MAX_CHARS` or they differ
 *  too much to mark. */
export function wordDiff(before: string, after: string): { before: WordRun[]; after: WordRun[] } | null {
  if (Math.max(before.length, after.length) > MAX_CHARS) return null;
  const diff = pieceDiff(pieces(before), pieces(after));
  return diff && { before: runs(diff, "del"), after: runs(diff, "add") };
}

/** The words of `text` and the spaces between them, in order. */
const pieces = (text: string) => text.split(/(\s+)/).filter(Boolean);

/** The side of `diff` that holds its `kind` pieces, neighbours joined. A space between two
 *  changed words is changed with them, so a rewritten phrase is one run. */
function runs(diff: DiffLine[], kind: "del" | "add"): WordRun[] {
  const side = diff.filter((piece) => piece.kind === "same" || piece.kind === kind);
  const out: WordRun[] = [];
  for (const [i, piece] of side.entries()) {
    const changed =
      piece.kind === kind || (!piece.text.trim() && side[i - 1]?.kind === kind && side[i + 1]?.kind === kind);
    const last = out.at(-1);
    if (last?.changed === changed) last.text += piece.text;
    else out.push({ changed, text: piece.text });
  }
  return out;
}
