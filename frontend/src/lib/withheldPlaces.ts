/** The places whose rows a change withholds, as Remove's confirm for everyone or the public
 *  and the dry run of a public grant or a repository's `public` audience name them: each
 *  place by its collection title, read on demand, and its rows in words. */
import type { WithheldTarget } from "../api";
import { andList, fmtCount, fmtInt } from "./format";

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
  if (p.counted) return `About ${fmtCount(p.rows, "row")}`;
  return p.rows ? `At least ${fmtCount(p.rows, "row")}` : "Some rows";
}

/** Why a place's rows stay withheld from readers outside the org once `public` is added, by
 *  the removal rule they were written under: everyone in the org read the namespace they
 *  came from, by a grant to everyone or as org-readable code. Adding `public` lapses no other
 *  rule's entries: a `default_label` or `public` one holds while the label or the public
 *  grant it rests on does. */
const WITHHELD_RULE_WORDS: Readonly<Record<string, string>> = {
  everyone: "written from places shared with everyone in the org",
  org_readable: "written from code everyone in the org reads",
};

/** A place's withheld rows by rule (`by_rule`), in words, a rule with no words by its name;
 *  a rule no count has estimated yet adds nothing. */
const byRuleWords = (byRule: Readonly<Record<string, number>> = {}): string[] =>
  Object.entries(byRule).flatMap(([rule, n]) =>
    n > 0 ? [`${fmtInt(n)} ${WITHHELD_RULE_WORDS[rule] ?? `by rule ${rule.replaceAll("_", " ")}`}`] : [],
  );

/** A dry run's line for a place whose rows stay withheld from readers outside the org once
 *  `public` is added: the place by `title`, its rows in words and by rule. */
export function staysWithheldLine(w: WithheldTarget, title: (ns: string) => string): string {
  const rules = byRuleWords(w.by_rule);
  return `${rowsWords({ rows: w.rows, counted: w.counted !== false })} in ${title(w.namespace)} ${w.rows === 1 ? "stays" : "stay"} withheld from readers outside the org${rules.length ? `: ${andList(rules)}` : ""}.`;
}

/** The line after a list of such places the server cut. */
export const MORE_WITHHELD_LINE = "More places hold such rows than shown.";
