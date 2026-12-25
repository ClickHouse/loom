/** The places whose rows a change withholds, as Remove's confirm for everyone or the public
 *  and a public grant's dry run name them: each place by its collection title, read on
 *  demand, and its rows in words. */
import { fmtInt } from "./format";

/** Names each of `namespaces` by its collection title, with its name beside a title that
 *  looks like another place's or another known collection's, loaded on demand as the boot
 *  loads it: only when there is a place to name. */
export async function placeTitles(org: string, namespaces: readonly string[]): Promise<(ns: string) => string> {
  if (!namespaces.length) return (ns) => ns;
  const places = await import("./collectionPlaces");
  const rows = (await places.sharedCollections(org).catch(() => null))?.collections ?? null;
  return places.withTwinNames(
    (ns) => places.collectionTitleOf(ns, rows, null),
    [...namespaces, ...places.knownCollections(rows, null)],
  );
}

/** How many rows of a place the confirm names: its estimate, a lower bound while one of the
 *  place's entries is not counted yet, or none at all before any count. The noun is "row" for
 *  one row either way, and the sentence after it is singular too. */
export function rowsWords(p: { rows: number; counted: boolean }): string {
  const noun = p.rows === 1 ? "row" : "rows";
  if (p.counted) return `About ${fmtInt(p.rows)} ${noun}`;
  return p.rows ? `At least ${fmtInt(p.rows)} ${noun}` : "Some rows";
}
