// The namespaces an Ask AI answer reads besides its home one, as Ask AI's picker and a
// namespace's Answers tab offer them: only what the caller reads (`namespace.list_mine` and
// `collection.list`), collections apart from the other kinds, each named as the Library
// names it. Pure, but for the bus a settings save tells (`settingsSaved`).
import type { CollectionEntry, MyNamespaceEntry } from "../api";
import { ANSWER_SET_READS, ANSWER_SET_READS_DEFAULT } from "./answerSetWords";
import { collectionTitle, looksRepeated, rowTitle } from "./collections";
import { isCollectionName } from "./namespace";

/** A namespace the caller reads, as a checklist lists it: its name, the title the Library
 *  shows for it, and whether it sits with the collections. */
export interface ReadName {
  namespace: string;
  title: string;
  collection: boolean;
}

export interface PickerGroup {
  label: "Collections" | "Personal and working namespaces";
  names: string[];
}

/** The groups a checklist shows, and the names among them the caller reads. */
export interface PickerListing {
  groups: PickerGroup[];
  listed: Set<string>;
}

/** Every namespace the caller reads, one entry per name: each collection `collection.list`
 *  serves (every page), which also holds those reached through a parent, a group or
 *  everyone, then each active `namespace.list_mine` row it does not name. The caller's own
 *  collection ("My files") and every kind but a collection sit with the namespaces. */
export function readNames(mine: readonly MyNamespaceEntry[], collections: readonly CollectionEntry[]): ReadName[] {
  const byName = new Map<string, ReadName>();
  for (const c of collections) {
    if (!byName.has(c.namespace))
      byName.set(c.namespace, { namespace: c.namespace, title: collectionTitle(c), collection: !c.personal });
  }
  for (const m of mine) {
    if (m.status !== "pending" && !byName.has(m.namespace))
      byName.set(m.namespace, { namespace: m.namespace, title: rowTitle(m), collection: m.kind === "collection" });
  }
  return [...byName.values()];
}

/** Each name's title: the one map every label of a list reads. */
export const titlesOf = (names: readonly ReadName[]): Map<string, string> =>
  new Map(names.map((n) => [n.namespace, n.title]));

const titleOf = (name: string, titles: ReadonlyMap<string, string>): string => titles.get(name) ?? name;

/** `names` (from `readNames`) in two groups, collections and every other kind, each sorted
 *  by its title then its name; `home` is left out, since an answer always reads it, and an
 *  empty group is dropped. `also`: names to show besides (stored members the Answers tab
 *  keeps), each one `names` does not hold after the listed ones of its kind
 *  (`isCollectionName`), in their order. `listed`: the names of `names`, the home left out,
 *  none of `also`'s added. */
export function pickerGroups(names: readonly ReadName[], home: string, also: readonly string[] = []): PickerListing {
  const shown = names
    .filter((n) => n.namespace !== home)
    .sort((a, b) => a.title.localeCompare(b.title) || a.namespace.localeCompare(b.namespace));
  const listed = new Set(shown.map((n) => n.namespace));
  const collections = shown.filter((n) => n.collection).map((n) => n.namespace);
  const others = shown.filter((n) => !n.collection).map((n) => n.namespace);
  const seen = new Set(listed).add(home);
  for (const n of also) {
    if (seen.has(n)) continue;
    seen.add(n);
    (isCollectionName(n) ? collections : others).push(n);
  }
  const groups: PickerGroup[] = [
    { label: "Collections", names: collections },
    { label: "Personal and working namespaces", names: others },
  ];
  return { groups: groups.filter((g) => g.names.length > 0), listed };
}

/** The stored default set within reach: the stored names the caller reads, in stored
 *  order. A server a release behind returns no set (`null`): none. */
export function preselected(stored: readonly string[] | null, listed: ReadonlySet<string>): string[] {
  return (stored ?? []).filter((n) => listed.has(n));
}

/** What the picker starts with: the remembered choice's names the caller still reads when
 *  one is remembered, else `pre`; cut to `limit - 1` names, the home counted, when the
 *  limit is known. */
export function chosenFor(
  remembered: readonly string[] | null,
  pre: readonly string[],
  listed: ReadonlySet<string>,
  limit: number,
): string[] {
  const start = remembered ? remembered.filter((n) => listed.has(n)) : [...pre];
  return limit > 0 ? start.slice(0, limit - 1) : start;
}

/** How a namespace reads: its title (`titlesOf`), else its name, with the name after a
 *  title another listed name shows too (`repeated`, from `repeatedLooks` over the listed
 *  titles). */
export function nameLabel(name: string, titles: ReadonlyMap<string, string>, repeated: Set<string>): string {
  const title = titleOf(name, titles);
  return title !== name && looksRepeated(title, repeated) ? `${title} (${name})` : title;
}

/** The chip: the home namespace and how many more an answer reads, or the server's
 *  default set while the reads load or after one failed (`chosen` null). */
export function chipLabel(home: string, chosen: readonly string[] | null, titles: ReadonlyMap<string, string>): string {
  return chosen === null ? ANSWER_SET_READS_DEFAULT : ANSWER_SET_READS(titleOf(home, titles), chosen.length);
}

/** Whether one more name would pass `limit`, the home counted. A limit of 0, from a
 *  server that does not report one, never stops a check: the server's refusal bounds it. */
export const atLimit = (chosen: readonly string[], limit: number): boolean => limit > 0 && chosen.length + 1 >= limit;

/** The groups with only the names whose name or title holds `q`, case folded; a group
 *  left empty is dropped. */
export function filtered(
  groups: readonly PickerGroup[],
  q: string,
  titles: ReadonlyMap<string, string>,
): PickerGroup[] {
  const needle = q.trim().toLowerCase();
  if (!needle) return [...groups];
  const holds = (n: string) => n.toLowerCase().includes(needle) || (titles.get(n) ?? "").toLowerCase().includes(needle);
  return groups.map((g) => ({ ...g, names: g.names.filter(holds) })).filter((g) => g.names.length > 0);
}

// The bus that tells a view a namespace's or a collection's settings were written in this
// tab, so one that keeps them read (Ask AI's answer set) reads them again. A settings save
// (`saveFields`) calls it once the server answered the write.

type Listener = (org: string, namespace: string) => void;

const listeners = new Set<Listener>();

/** Tell every listener that the settings of `namespace` in `org` were written. */
export function settingsSaved(org: string, namespace: string): void {
  for (const listener of listeners) listener(org, namespace);
}

/** Call `listener` after each settings write in this tab; returns the unsubscribe. */
export function onSettingsSaved(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
