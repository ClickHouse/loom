/**
 * How a collection is named outside the Library: by its title and its place, never as a
 * namespace. Its `col-…` name is its address, shown in details, and beside a title that looks
 * like another. The bus that tells the Library's lists a collection changed
 * (`onCollectionsChanged`) sits beside the shared-read invalidation every write already calls.
 *
 * The boot loads this module on demand, so the index chunk does not carry it.
 */
import { useEffect, useState } from "react";
import { listCollections, type CollectionEntry, type CollectionListPage, type MyNamespaceEntry } from "../api";
import {
  COLLECTIONS_PAGES,
  collectionTitle,
  distinctTitle,
  looksRepeated,
  repeatedLooks,
  repeatedTitles,
  rowTitle,
} from "./collections";
import { isCollectionName, isPersonalCollection, type LandingTarget } from "./namespace";
import type { CollectionScope } from "./suitesPlace";
import { offersCollection } from "./tokenScope";
import { invalidateShared, shared } from "./sharedReads";

const COLLECTIONS_KEY = "collections:";

/** The first page of the collections the caller can read (`collection.list`): one shared
 *  read per org per 30 s, however many views ask. */
export function sharedCollections(org: string): Promise<CollectionListPage> {
  return shared(`${COLLECTIONS_KEY}${org}`, 30_000, () => listCollections(org));
}

/** Every collection the caller reads, as far as the Library lists them. */
export interface EveryCollection {
  rows: CollectionEntry[];
  /** More pages follow the Library's bound (`COLLECTIONS_LISTED`). */
  truncated: boolean;
}

/** Every collection the caller can read in `org` (`collection.list`), page by page up to
 *  the Library's bound (`COLLECTIONS_PAGES`), one row per name: pages read from replicas
 *  that disagree can list one twice. */
export async function readCollections(
  org: string,
  opts: { signal?: AbortSignal; includeDocumentCounts?: boolean } = {},
): Promise<EveryCollection> {
  const byName = new Map<string, CollectionEntry>();
  let cursor: string | null = null;
  for (let page = 0; page < COLLECTIONS_PAGES; page++) {
    const r = await listCollections(org, { ...opts, cursor });
    for (const c of r.collections) if (!byName.has(c.namespace)) byName.set(c.namespace, c);
    cursor = r.next_cursor;
    if (!cursor) break;
  }
  return { rows: [...byName.values()], truncated: !!cursor };
}

/** `readCollections` without document counts: one shared read per org per 30 s, however
 *  many views ask (Ask AI's answer set, the Answers tab). A write to a collection forgets
 *  it (`invalidateSharedCollections`). No org name holds a colon, so its key never equals
 *  a `sharedCollections` key. */
export function sharedEveryCollection(org: string): Promise<EveryCollection> {
  return shared(`${COLLECTIONS_KEY}${org}:every`, 30_000, () => readCollections(org));
}

/** `sharedEveryCollection` for a view: the read, null while it is out, or "failed". */
export function useEveryCollection(org: string): EveryCollection | "failed" | null {
  // Kept with the org it answers for, so another org's rows never show for this one.
  const [read, setRead] = useState<{ org: string; every: EveryCollection | "failed" } | null>(null);
  useEffect(() => {
    let live = true;
    sharedEveryCollection(org).then(
      (every) => live && setRead({ org, every }),
      () => live && setRead({ org, every: "failed" }),
    );
    return () => {
      live = false;
    };
  }, [org]);
  return read?.org === org ? read.every : null;
}

/** A collection a write just created, which the Library's lists wait for: its name and org. */
export type AwaitedCollection = { name: string; org: string };

const changeListeners = new Set<(made?: AwaitedCollection) => void>();

/** For a write that changes a collection: the next asker reads `collection.list` afresh, and
 *  the Library's lists (useReadableCollections) read it again, asking again a few times while
 *  `made`, when given, is not listed yet. */
export function invalidateSharedCollections(made?: AwaitedCollection): void {
  invalidateShared(COLLECTIONS_KEY);
  for (const listener of changeListeners) listener(made);
}

/** Call `listener` after each write to a collection, with the collection it made, if any;
 *  returns the unsubscribe. */
export function onCollectionsChanged(listener: (made?: AwaitedCollection) => void): () => void {
  changeListeners.add(listener);
  return () => {
    changeListeners.delete(listener);
  };
}

/** Whether `m` is a direct grant on a shared collection, one the collection gate admits: not
 *  a claim-only or inherited row, not a pending one, not the person's own. */
function grantsSharedCollection(m: MyNamespaceEntry): boolean {
  return offersCollection(m) && !isPersonalCollection(m.namespace) && (m.status ?? "active") === "active";
}

/** Where an account that would land on Setup lands: the Library when it reads a shared
 *  collection. `collection.list` decides, since it applies the gate's rules (and holds those
 *  reached through a parent, a group or everyone); when it cannot be read, a direct grant in
 *  the account's own rows does. */
export async function landingWithCollections(org: string, mine: readonly MyNamespaceEntry[]): Promise<LandingTarget> {
  const page = await sharedCollections(org).catch(() => null);
  const shared = page ? page.collections.some((c) => !c.personal) : mine.some(grantsSharedCollection);
  return { view: shared ? "knowledge" : "setup", namespace: null };
}

/** How deep a place is walked before it stops: deeper than any tree the server allows. */
const MAX_DEPTH = 32;

/** The viewer's first page of `collection.list`, and whether it is the whole list. */
export interface CollectionsRead {
  rows: CollectionEntry[];
  complete: boolean;
}

/** Whether `namespace` is another person's own collection: a personal one the viewer's whole
 *  `collection.list` does not hold (an end user's own is there, as "My files"). Unknown, so
 *  false, until that list answers, and while more pages follow: the name is shown then. */
export function isOthersPersonal(namespace: string, read: CollectionsRead | null): boolean {
  if (!read?.complete || !isPersonalCollection(namespace)) return false;
  return !read.rows.some((c) => c.namespace === namespace);
}

/** A collection's title for its name: its `collection.list` row's ("My files" for the
 *  user's own, the one personal collection that list holds), else the title its list_mine
 *  row carries, else its name. */
export function collectionTitleOf(
  namespace: string,
  rows: readonly CollectionEntry[] | null,
  mine: readonly MyNamespaceEntry[] | null,
): string {
  const row = rows?.find((c) => c.namespace === namespace);
  if (row) return collectionTitle(row);
  const listed = mine?.find((m) => m.namespace === namespace);
  return listed ? rowTitle(listed) : namespace;
}

/** Where a collection sits, its own title left out: the steps above it from the top of the
 *  Documents page, ["Documents", "Papers"] (["Documents"] for a top-level one), drawn by
 *  `ui/PathSteps`. A parent the caller cannot read is "…", and the walk stops there. Empty
 *  without its row (the list not read yet, failed, or not holding it): the place is not
 *  known, so none is claimed. */
export function collectionPlace(namespace: string, rows: readonly CollectionEntry[] | null): string[] {
  const byName = new Map((rows ?? []).map((c) => [c.namespace, c]));
  const row = byName.get(namespace);
  if (!row) return [];
  const titles: string[] = [];
  let parent = row.parent;
  for (let depth = 0; parent && depth < MAX_DEPTH; depth++) {
    const at = byName.get(parent);
    if (!at) {
      titles.unshift("…");
      break;
    }
    titles.unshift(collectionTitle(at));
    parent = at.parent;
  }
  return ["Documents", ...titles];
}

/** The first page of the collections the caller reads (one shared read per page), or null
 *  until it answers or when it fails: callers then fall back to the list_mine title. */
export function useSharedCollections(org: string | null | undefined): CollectionEntry[] | null {
  return useSharedCollectionsRead(org)?.rows ?? null;
}

/** `useSharedCollections`, with whether the first page is the whole list. */
export function useSharedCollectionsRead(org: string | null | undefined): CollectionsRead | null {
  // Kept with the org it answers for: a name is unique within one org only, so another
  // org's rows never name this one's, not even for the render that switches.
  const [read, setRead] = useState<{ org: string; read: CollectionsRead } | null>(null);
  useEffect(() => {
    if (!org) return;
    let live = true;
    sharedCollections(org)
      .then((page) => live && setRead({ org, read: { rows: page.collections, complete: !page.next_cursor } }))
      .catch(() => live && setRead(null));
    return () => {
      live = false;
    };
  }, [org]);
  return read && read.org === org ? read.read : null;
}

/** The place `scope` reads, by name: a shared collection's title (its `col-…` name until
 *  `collection.list` names it, beside it when two titles look the same), else the
 *  namespace. */
export function useScopeTitle(scope: CollectionScope): string {
  const rows = useSharedCollections(scope.collection ? scope.org : null);
  if (scope.collection === null) return scope.namespace;
  const row = rows?.find((c) => c.namespace === scope.collection);
  return rows && row ? distinctTitle(row, repeatedTitles(rows)) : scope.collection;
}

/** `label`, with a collection's `col-…` name beside it when another of `names` (a collection,
 *  a namespace or a repository) looks the same, case, spacing and invisible characters aside. */
export function withTwinNames(label: (ns: string) => string, names: readonly string[]): (ns: string) => string {
  const repeated = repeatedLooks([...new Set(names)].map(label));
  return (ns) => {
    const shown = label(ns);
    // Already named: the label is the name, or ends with it ("the collection col-x").
    const named = shown === ns || shown.endsWith(` ${ns}`);
    return isCollectionName(ns) && !named && looksRepeated(shown, repeated) ? `${shown} (${ns})` : shown;
  };
}

/** Every collection the viewer knows of (its `collection.list` rows and list_mine rows), the
 *  names a look-alike is told apart from (`withTwinNames`), as the Library does. */
export function knownCollections(
  rows: readonly CollectionEntry[] | null,
  mine: readonly MyNamespaceEntry[] | null,
): string[] {
  return [...(rows ?? []).map((c) => c.namespace), ...(mine ?? []).map((m) => m.namespace).filter(isCollectionName)];
}

/** Whether the viewer is known to read a collection: a direct grant on one in its list_mine
 *  rows (`grantsSharedCollection`), or a shared one in `collection.list`, which also holds
 *  those reached through a parent, a group or everyone. False until one of them says so: a
 *  line about collections then appears once, never shown and taken back from someone who
 *  reads none. */
export function readsCollections(
  rows: readonly CollectionEntry[] | null,
  mine: readonly MyNamespaceEntry[] | null,
): boolean {
  // One's own collection is not one a `*` token could be told to read: never counted.
  return !!mine?.some(grantsSharedCollection) || !!rows?.some((c) => !c.personal);
}
