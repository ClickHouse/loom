import { displaySubject, relativeTime } from "../../lib/format";

/** Who saved a revision, as a name: the server records `kind:subject`. Here rather than
 *  from the tasks client's module, which the Skills page would load for this one line. */
export function authorName(author: string): string {
  return displaySubject(author.replace(/^(human|process):/, ""));
}

/** "Revision 3 by alice, saved 2h ago": a revision, who saved it and when, each part when
 *  the server answered it. */
export function revisionLine(revision: number, author: string, savedAt: string | null): string {
  const by = author ? ` by ${authorName(author)}` : "";
  const when = relativeTime(savedAt);
  return `Revision ${revision}${by}${when ? `, saved ${when}` : ""}`;
}

/** A line with its first letter in lower case, for the middle of a sentence. */
export const lowerFirst = (line: string) => line.charAt(0).toLowerCase() + line.slice(1);
