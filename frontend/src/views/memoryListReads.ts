import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  bulkGetMemories,
  listMemories,
  searchMemory,
  type Coverage,
  type Identity,
  type MemoryListEntry,
  type MemoryListResponse,
  type SearchHit,
  type TypeCheck,
} from "../api";
import { CARD_VALUE_CHARS } from "../components/MemoryCard";
import { toastError, toastErrorLine } from "../components/Toast";
import { errorRequestId } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect, useVisiblePoll } from "../lib/hooks";
import {
  KEYWORD_PAGE,
  searchReadIds,
  keywordThenRanked,
  listPages,
  hasWriterTuple,
  resolveSearchWriter,
  hitIdentity,
  rowIdOf,
} from "../lib/memoriesSearch";
import { pastCoverage } from "../lib/pastTimeWords";
import { notesOf, withNotes, withPrivateHits } from "../lib/privateNotes";
import type { TypeRefusal } from "./recent/EntityTypeSelect";

// The fields the page and its cards read. Field names are a quarter of a row, so a field
// the page does not read costs on every row. `sensitivity`, which marks a high row sent
// without its value, and `stage`, which marks an undecided one, come with every entry, so
// they are not named (a replica a release behind refuses a field it does not know).
// `status` is how the Conflicted status keeps a row by its own status, not by a key another
// agent's or user's row shares.
const LIVE_LIST_FIELDS = [
  "memory_key",
  "memory_type",
  "value",
  "tags",
  "created_at",
  "pinned",
  "agent",
  "user_id",
  "session_id",
  "tombstoned_at",
  "verified_by",
  "verification",
  "status",
  // The revision a hit's guidance was made for.
  "version_text",
];
// A deleted or expired row's footer reads `expires_at`, from which an expired row's days left
// to restore count, and `source_trace`, which says whether the decision cascade retired the
// row or deleted it for good, or that its text is refused. The live list shows no such row
// (`expired` comes with every entry), so it names neither. A search is not read again when
// the Status changes, and its marker and keyword reads can add an expired row beyond the
// loaded page.
const WITH_RESTORE_FIELDS = [...LIVE_LIST_FIELDS, "expires_at", "source_trace"];

/** The marker an instruction-file line or a rules PR carries for a memory: the first 12 hex
 *  digits of its id and the first 8 of its content hash. Pasted into the search, it lists
 *  that memory. */
const MARKER = /^loom:[0-9a-f]{12}\.[0-9a-f]{8}$/;

/** Whether the typed search is a pasted marker, which names one memory and is not words. */
export function isMarker(text: string): boolean {
  return MARKER.test(text.trim());
}

/** The instruction-file statuses, as memory.list's `instruction_state` asks for them. */
const INSTRUCTION_STATES: Partial<Record<string, "present" | "declined">> = {
  in_file: "present",
  declined_in_review: "declined",
};

/** The scope statuses, as memory.list's `applies` asks for them. */
export const APPLIES: Partial<Record<string, "session" | "branch" | "person" | "ended">> = {
  session_only: "session",
  branch_only: "branch",
  person_only: "person",
  scope_ended: "ended",
};

/** What every read of the list under `filter` asks but its page and its agent, which the
 *  server applies to no private note. */
function listRequest(filter: ListFilter, showDeleted: boolean) {
  return {
    include_tombstoned: showDeleted,
    deletedOnly: showDeleted,
    tags: filter.tags,
    pinnedOnly: filter.status === "pinned" && !showDeleted,
    conflictedOnly: filter.status === "conflicted" && !showDeleted,
    undecidedOnly: filter.status === "undecided" && !showDeleted,
    keptOnly: filter.status === "kept" && !showDeleted,
    instructionState: showDeleted ? undefined : INSTRUCTION_STATES[filter.status],
    applies: showDeleted ? undefined : APPLIES[filter.status],
    fields: showDeleted ? WITH_RESTORE_FIELDS : LIVE_LIST_FIELDS,
    previewChars: CARD_VALUE_CHARS,
  };
}

/** A tag and agent filter: what a search's keyword half reads with; its ranked half reads the agent. */
export interface TagAgentFilter {
  tags: string[];
  agent: string;
}

/** What the list reads from the server: the tags, the agent and the status. */
export interface ListFilter extends TagAgentFilter {
  status: string;
}

type AnyFilter = TagAgentFilter & { status?: string };

/** The same tags (in order), agent and status. */
export function sameFilter(a: AnyFilter, b: AnyFilter): boolean {
  return (
    a.agent === b.agent &&
    a.status === b.status &&
    a.tags.length === b.tags.length &&
    a.tags.every((t, i) => t === b.tags[i])
  );
}

/** The filter object last seen with these values, so an effect keyed on it runs only when
 *  a value changes, not on every render that builds a new object. */
export function useSameFilter<T extends AnyFilter>(next: T): T {
  const [kept, setKept] = useState(next);
  if (sameFilter(kept, next)) return kept;
  setKept(next);
  return next;
}

// A search card is a list preview even when its row was outside the loaded pages.
export async function readSearchPreview(
  identity: Identity,
  hit: SearchHit,
  signal: AbortSignal,
): Promise<(MemoryListEntry & { namespace: string }) | null> {
  // A chunk has no row of its own to list: its excerpt is the preview, with no writer, so
  // nothing acts on it.
  if (hit.memory_key.startsWith("chunk:"))
    return {
      memory_key: hit.memory_key,
      memory_type: hit.memory_type,
      confidence: hit.confidence,
      version: hit.version ?? 0,
      created_at: hit.created_at ?? "",
      expires_at: null,
      pinned: false,
      tags: hit.tags ?? [],
      namespace: hit.namespace || identity.namespace,
      value: hit.content_excerpt,
    };
  // A hit that names no user or session is read only once one writer holds its key, as the
  // header search and Recall Lab read it: a namesake's row is not this hit's preview. A stored
  // `-` or `_shared` writer is read as its own row.
  const writer = hasWriterTuple(hit) ? hit : await resolveSearchWriter(identity, hit, signal);
  if (!writer) return null;
  // The list is read in the writer's namespace, so its entries (which carry none) match there.
  const namespace = writer.namespace || identity.namespace;
  const scope = {
    ...identity,
    namespace,
    user_id: writer.user_id,
    session_id: writer.session_id,
  };
  const key = hitIdentity(namespace, { ...hit, ...writer });
  for await (const page of listPages(scope, KEYWORD_PAGE, {
    agent: writer.agent,
    prefix: hit.memory_key,
    fields: WITH_RESTORE_FIELDS,
    previewChars: CARD_VALUE_CHARS,
    signal,
  })) {
    const entry = page.entries.find((row) => rowIdOf(namespace, row) === key);
    if (entry) return { ...entry, namespace, value: entry.value ?? null };
  }
  return null;
}

// Preview reads a search runs at once: the server has no multi-key list, so a result page
// of unseen hits is read a few at a time rather than all together.
const PREVIEWS_IN_FLIGHT = 4;

async function readSearchPreviews(
  identity: Identity,
  hits: SearchHit[],
  signal: AbortSignal,
): Promise<(MemoryListEntry | null)[]> {
  const out: (MemoryListEntry | null)[] = hits.map(() => null);
  let next = 0;
  const worker = async () => {
    for (let i = next++; i < hits.length && !signal.aborted; i = next++) {
      out[i] = await readSearchPreview(identity, hits[i], signal).catch(() => null);
    }
  };
  await Promise.all(Array.from({ length: Math.min(PREVIEWS_IN_FLIGHT, hits.length) }, worker));
  return out;
}

/**
 * The Memories search: the rows holding the typed words, then the server's ranking, read
 * for `rawQuery` under the list's tag and agent filter. `entries` is the page the list
 * holds, so a hit outside it is read on its own.
 *
 * With `reviewedOnly` the ranked search is asked for the rows a person other than their
 * writer verified, and its hits are the whole list: the keyword read applies no such rule,
 * so it is not made. A hit is a row only when it names its writer. An answer the server did
 * not filter (`reviewFilter: "ignored"`) or whose review read failed (`"unchecked"`) shows
 * no hit at all.
 *
 * `entityType` asks it for the rows naming an entity of that type, under the same rules: no
 * keyword read, a hit only as the row of its writer, and no hit when the server ignored the
 * field (`typeFilter: "ignored"`) or refused the type as unknown (`"unknown"`) or pending
 * (`"pending"`) here.
 */
export function useMemorySearch(
  identity: Identity,
  rawQuery: string,
  filter: TagAgentFilter,
  entries: MemoryListEntry[] | null,
  memoriesVersion: number,
  reviewedOnly = false,
  entityType = "",
) {
  // A filter only the ranked search applies: the keyword and marker reads know neither.
  const searchOnly = reviewedOnly || entityType !== "";
  // Ordered array (not Set) to preserve the server's relevance ranking. Each entry is a row's
  // whole identity (`rowIdOf`), not its key: two rows of one key in different sessions
  // are two rows. Null = no active search.
  const [searchHits, setSearchHits] = useState<string[] | null>(null);
  // Per-hit ranking evidence: the server's `explanation` and `score_components`, keyed by
  // the row's identity, rendered under each card while a search is active so the list says why a
  // row is there.
  const [searchWhy, setSearchWhy] = useState<Map<string, SearchHit>>(new Map());
  // Full rows for search hits that fell outside the preloaded window,
  // fetched on-demand so they still render (keyed by the row's identity).
  const [searchExtra, setSearchExtra] = useState<Map<string, MemoryListEntry>>(new Map());
  const [searchAbstain, setSearchAbstain] = useState<string | null>(null);
  // Why the ranked search failed (a refusal's own words), until the next ranking starts.
  const [rankedError, setRankedError] = useState<string | null>(null);
  // What the ranked answer on screen left out, in the server's notes; emptied wherever the
  // ranked failure is, so a note never outlives the answer that carried it.
  const [searchNotes, setSearchNotes] = useState<string[]>([]);
  // The rows whose value or key holds the typed text (newest first, ahead of the ranked
  // hits) and how many the namespace holds in all — a ranked search returns its top k, so
  // a word that 150 memories name would otherwise hide the newest of them.
  // Both count the namespace's rows, none of the reader's private notes among the keys.
  const [keywordTotal, setKeywordTotal] = useState(0);
  const [keywordShown, setKeywordShown] = useState(0);
  const [keywordKeys, setKeywordKeys] = useState<Set<string>>(new Set());
  // The text those rows hold: the query they were read for, not what the box says now.
  const [keywordFor, setKeywordFor] = useState("");
  const [searching, setSearching] = useState(false);
  // The keyword rows are on screen and the ranked search is still answering.
  const [ranking, setRanking] = useState(false);
  // The ranked search for the query being shown. A tag change runs the keyword read again
  // but awaits this same search: the tags are not one of its inputs, and each new one costs
  // an embedding. The agent is: it narrows what the search reads.
  const rankedRef = useRef<{ key: string; promise: ReturnType<typeof searchMemory>; ac: AbortController } | null>(null);
  useEffect(() => () => rankedRef.current?.ac.abort(), []);
  // The ranked keys on screen, for the namespace and query they ranked: a search run again
  // for the same query (after a write here) keeps them while it ranks again.
  const rankedShownRef = useRef<{ key: string; keys: string[] } | null>(null);
  // Why a `reviewedOnly` answer shows no hit: the server ignored the field, or could not
  // read the reviews. Null for an answer that was filtered, and without the filter.
  const [reviewFilter, setReviewFilter] = useState<"ignored" | "unchecked" | null>(null);
  // Why an `entityType` answer shows no hit, and how the shown one checked its hits.
  const [typeFilter, setTypeFilter] = useState<"ignored" | TypeRefusal | null>(null);
  const [typeCheck, setTypeCheck] = useState<TypeCheck | null>(null);
  // The search is a pasted marker and no memory of this namespace carries it.
  const [markerMissing, setMarkerMissing] = useState(false);
  // Counts the searches run again by hand (`retry`): part of the ranked search's key.
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  // Another namespace's results are not this one's, and an unfiltered answer's rows are not
  // the filtered one's: they go during render, before the next paint can use them.
  const scopeKey = `${identity.org}/${identity.namespace}\n${reviewedOnly}\n${entityType}`;
  const [stateFor, setStateFor] = useState(scopeKey);
  if (stateFor !== scopeKey) {
    setStateFor(scopeKey);
    setReviewFilter(null);
    setTypeFilter(null);
    setTypeCheck(null);
    setSearchHits(null);
    setSearchWhy(new Map());
    setSearchExtra(new Map());
    setKeywordKeys(new Set());
    setKeywordFor("");
    setKeywordTotal(0);
    setRanking(false);
    setSearching(false);
    setSearchAbstain(null);
    setRankedError(null);
    setSearchNotes([]);
    setMarkerMissing(false);
  }
  // Latest preloaded entries, read inside the search effect without making
  // it a dependency (that would re-run search on every 8s poll).
  const entriesRef = useRef<MemoryListEntry[]>([]);

  useEffect(() => {
    // Only the natural-language portion is the search; `tag:` and `agent:` filter the list.
    // One character is not a query — the box waits for two, and a search a newer
    // keystroke made stale is aborted rather than raced (two answers would compete for
    // the same state).
    if (!rawQuery || rawQuery.trim().length < 2) {
      setSearchHits(null);
      setSearchAbstain(null);
      setSearchExtra(new Map());
      setSearchWhy(new Map());
      setKeywordKeys(new Set());
      setKeywordFor("");
      setKeywordTotal(0);
      setRanking(false);
      setRankedError(null);
      setSearchNotes([]);
      setReviewFilter(null);
      setTypeFilter(null);
      setTypeCheck(null);
      setMarkerMissing(false);
      // A search cut short (the box cleared while it read) is not still searching.
      setSearching(false);
      rankedRef.current?.ac.abort();
      rankedRef.current = null;
      rankedShownRef.current = null;
      return;
    }
    let cancelled = false;
    const ac = new AbortController();
    const idOf = (r: Parameters<typeof rowIdOf>[1]) => rowIdOf(identity.namespace, r);
    const hitId = (h: Parameters<typeof rowIdOf>[1]) => hitIdentity(identity.namespace, h);
    const t = setTimeout(async () => {
      setSearching(true);
      setMarkerMissing(false);
      try {
        // A pasted marker names one memory by its id: it is listed by the marker, with no
        // ranked search (a marker is not words). The marker read applies no review rule, so
        // under "Verified by another person" the box searches as for any words.
        if (!searchOnly && isMarker(rawQuery)) {
          rankedRef.current?.ac.abort();
          rankedRef.current = null;
          rankedShownRef.current = null;
          const r = await listMemories(identity, KEYWORD_PAGE, {
            marker: rawQuery.trim(),
            fields: WITH_RESTORE_FIELDS,
            previewChars: CARD_VALUE_CHARS,
            signal: ac.signal,
          });
          if (cancelled) return;
          // A replica that predates `marker` ignores it and lists the whole namespace: the
          // box then searches as words.
          if (!(r.ignored_args ?? []).includes("marker")) {
            const have = new Set(entriesRef.current.map(idOf));
            const named = withNotes(r.entries, notesOf(r));
            setSearchHits(named.map(idOf));
            setSearchExtra(new Map(named.filter((e) => !have.has(idOf(e))).map((e) => [idOf(e), e] as const)));
            setSearchWhy(new Map());
            setKeywordKeys(new Set());
            setKeywordFor("");
            setKeywordTotal(0);
            setSearchAbstain(null);
            setRankedError(null);
            setSearchNotes([]);
            setReviewFilter(null);
            setRanking(false);
            setMarkerMissing(named.length === 0);
            return;
          }
        }
        // `explain: true` keeps `explanation` / `score_components` on the
        // wire, so the list can say why each hit ranked where it did.
        // `legs: ["memory"]`: this page renders memory cards and never a session digest,
        // so the session-summary legs stay out.
        // The keyword list and the ranked search start together. The keyword rows paint as
        // soon as they arrive (a few hundred ms) and the ranked hits join them when the
        // search answers (it embeds the query first); a failed keyword read leaves the
        // ranked hits standing.
        // A local write (memoriesVersion) searches and ranks again, so a hit deleted or pinned
        // here shows as it now is; so does an agent change, as the search reads that agent's
        // rows alone. A tag change alone reuses the ranking. The filter is part of the key:
        // an unfiltered answer is never reused for the filtered list, or the other way.
        const mode = `${reviewedOnly}\n${entityType}\n${attempt}`;
        const rankedKey = `${identity.org}/${identity.namespace}\n${filter.agent}\n${memoriesVersion}\n${mode}\n${rawQuery}`;
        if (rankedRef.current?.key !== rankedKey) {
          rankedRef.current?.ac.abort();
          setRankedError(null);
          setSearchNotes([]);
          setReviewFilter(null);
          setTypeFilter(null);
          setTypeCheck(null);
          const rac = new AbortController();
          const promise = searchMemory(identity, rawQuery, {
            agent: filter.agent || undefined,
            ...searchReadIds(identity),
            top_k: 50,
            explain: true,
            legs: ["memory"],
            // The excerpt is a chunk card's only text; `none` clears it on every hit.
            bodies: "excerpt",
            ...(reviewedOnly ? { reviewed_only: true } : {}),
            ...(entityType ? { entity_type: entityType } : {}),
            signal: rac.signal,
          });
          // Awaited below; a rejection before then is not unhandled, and is not kept for the
          // next run to reuse.
          promise.catch(() => {
            if (rankedRef.current?.promise === promise) rankedRef.current = null;
          });
          rankedRef.current = { key: rankedKey, promise, ac: rac };
        }
        const ranked = rankedRef.current.promise;
        // The keyword read holds rows nobody reviewed and rows of every type: under either
        // filter it is not made.
        const kw = searchOnly
          ? null
          : await listMemories(identity, KEYWORD_PAGE, {
              contains: rawQuery.trim(),
              tags: filter.tags,
              agent: filter.agent || undefined,
              fields: WITH_RESTORE_FIELDS,
              previewChars: CARD_VALUE_CHARS,
              signal: ac.signal,
            }).catch(() => null);
        if (cancelled) return;
        const kwEntries = kw ? withNotes(kw.entries, notesOf(kw)) : [];
        const kwOwn = kwEntries.map(idOf);
        const kwKeys = new Set(kwOwn);
        const have = new Set(entriesRef.current.map(idOf));
        // A hit is held only by the row it names in full; one that names less is resolved
        // below before it is ranked.
        const held = new Set([...entriesRef.current, ...kwEntries].map(idOf));
        const kwExtra = kwEntries.filter((e) => !have.has(idOf(e))).map((e) => [idOf(e), e] as const);
        setKeywordKeys(kwKeys);
        setKeywordFor(rawQuery.trim());
        setKeywordTotal(kw?.total ?? 0);
        setKeywordShown(kw?.entries.length ?? 0);
        // The ranked keys shown for this same query, kept until the new ranking answers, so
        // the list does not shrink to the keyword rows and grow back after a write. Only
        // those the page or the keyword read holds: a copy read before a write is not today's.
        const shownKey = `${identity.org}/${identity.namespace}\n${filter.agent}\n${reviewedOnly}\n${entityType}\n${rawQuery}`;
        const kept = (rankedShownRef.current?.key === shownKey ? rankedShownRef.current.keys : []).filter((k) =>
          held.has(k),
        );
        if (kwKeys.size > 0) {
          setSearchHits(keywordThenRanked(kwOwn, kept));
          setSearchExtra(new Map(kwExtra));
          if (kept.length === 0) setSearchWhy(new Map());
          // Rows hold the words: no low-confidence note from an earlier query.
          setSearchAbstain(null);
          setSearching(false);
          setRanking(true);
        }
        // A failed ranked search keeps the keyword rows on screen; with none, the list
        // empties. Either way the failure is said.
        const [r, failure] = await ranked.then(
          (res) => [res, null] as const,
          (e: unknown) => [null, e] as const,
        );
        if (cancelled) return;
        if (r === null) {
          setRanking(false);
          // A type retired since the select was read, or still pending, is said under the
          // select, in the page's words; any other failure in the server's.
          const refused = entityType !== "" ? typeRefused(failure) : null;
          setTypeFilter(refused);
          setRankedError(refused ? null : humanizeError(failure, { bare: true, read: true }));
          setSearchNotes([]);
          // The new ranking failed: the hits kept from the last one are not today's, so the
          // list goes back to the keyword rows and the next run keeps none of them.
          rankedShownRef.current = null;
          if (kwKeys.size === 0) {
            setSearchHits([]);
            setSearchExtra(new Map());
            setSearchWhy(new Map());
            setSearchAbstain(null);
          } else if (kept.length > 0) {
            setSearchHits(kwOwn);
            setSearchExtra(new Map(kwExtra));
            setSearchWhy(new Map());
          }
          return;
        }
        // Every note of the answer, before the review filter decides: an answer that shows
        // no row keeps its notes too.
        setSearchNotes(r.degraded ?? []);
        setTypeCheck(r.type_check ?? null);
        // An answer the server did not filter, by review or by type, or whose review read
        // failed, shows no row: its hits would stand under a filter they did not pass.
        const unfiltered = !reviewedOnly
          ? null
          : (r.ignored_args ?? []).includes("reviewed_only")
            ? ("ignored" as const)
            : (r.degraded ?? []).some((note) => note.includes("review_check"))
              ? ("unchecked" as const)
              : null;
        const untyped = entityType !== "" && (r.ignored_args ?? []).includes("entity_type");
        if (unfiltered || untyped) {
          rankedShownRef.current = null;
          setReviewFilter(unfiltered);
          setTypeFilter(untyped ? "ignored" : null);
          setRanking(false);
          setSearchHits([]);
          setSearchExtra(new Map());
          setSearchWhy(new Map());
          setSearchAbstain(null);
          return;
        }
        // Under the filter a hit is shown as the row of the writer it names; one that names
        // none could only be matched by its key, which another writer's row shares.
        const results = withPrivateHits(r.results || [], r.private_results).filter(
          (h) => !searchOnly || hasWriterTuple(h),
        );
        // A hit held by a loaded row is settled and shows now; one outside the loaded rows
        // is read on its own, and one that named less than its writer is ranked as the row
        // it resolved to. Ranking stays in progress only while those reads run, so no id
        // that matches no row is ever shown.
        const unseen = results.filter((h) => !held.has(hitId(h)));
        const commit = (resolved: Map<string, string>, fetched: (MemoryListEntry | null)[]) => {
          const at = (id: string) => resolved.get(id) ?? id;
          const done = unseen.length === 0 || fetched.length > 0;
          const shown = results.filter((h) => done || held.has(hitId(h)));
          const ids = shown.map((h) => at(hitId(h)));
          if (done) rankedShownRef.current = { key: shownKey, keys: ids };
          setRanking(!done);
          setSearchHits(keywordThenRanked(kwOwn, ids));
          // A hit that names its writer in full, or one resolved to its row, carries its
          // scores and guidance on that row; one left unresolved is not told from another
          // session's row of its key.
          setSearchWhy(
            new Map(
              shown.flatMap((h) => (hasWriterTuple(h) || resolved.has(hitId(h)) ? [[at(hitId(h)), h] as const] : [])),
            ),
          );
          // The server hedges (abstain) when the top hit is below threshold;
          // surface it so weak matches aren't read as confident answers. It judges the
          // namespace's hits alone, so a private note's match does not lift it.
          setSearchAbstain(
            r.abstain && !kw?.entries.length
              ? r.abstain_reason || "No strong match — showing best-effort results."
              : null,
          );
          // Keep ranked hits that fell outside the loaded list window.
          setSearchExtra(
            new Map([
              ...kwExtra,
              ...fetched.filter((e): e is NonNullable<typeof e> => e !== null).map((e) => [idOf(e), e] as const),
            ]),
          );
        };
        commit(new Map(), []);
        setSearching(false);
        if (unseen.length === 0) return;
        const fetched = await readSearchPreviews(identity, unseen, ac.signal);
        if (cancelled) return;
        commit(
          new Map(
            unseen.flatMap((h, i) => {
              const e = fetched[i];
              return e ? [[hitId(h), idOf(e)] as const] : [];
            }),
          ),
          fetched,
        );
      } catch (e) {
        if (!cancelled) {
          rankedShownRef.current = null;
          setRankedError(humanizeError(e, { bare: true, read: true }));
          setSearchNotes([]);
          setSearchHits([]);
          setSearchAbstain(null);
          setSearchExtra(new Map());
          setSearchWhy(new Map());
          setKeywordKeys(new Set());
          setKeywordFor("");
          setKeywordTotal(0);
          setRanking(false);
        }
      } finally {
        if (!cancelled) setSearching(false);
      }
    }, 200);
    return () => {
      cancelled = true;
      clearTimeout(t);
      ac.abort();
    };
  }, [rawQuery, identity, filter, memoriesVersion, reviewedOnly, entityType, searchOnly, attempt]);

  // Keep entriesRef current for the search effect (which reads it without
  // subscribing, to avoid re-running on every poll refresh).
  useEffect(() => {
    entriesRef.current = entries ?? [];
  }, [entries]);

  return {
    searchHits,
    searchWhy,
    searchExtra,
    searchAbstain,
    rankedError,
    searchNotes,
    keywordTotal,
    keywordShown,
    keywordKeys,
    keywordFor,
    searching,
    ranking,
    reviewFilter,
    typeFilter,
    typeCheck,
    markerMissing,
    retry,
  };
}

/** Why a search refused the asked type as not an accepted one where it reads; null for any
 *  other failure. */
function typeRefused(e: unknown): TypeRefusal | null {
  const reason = e instanceof ApiError ? e.detail.reason : undefined;
  if (reason === "entity_type_unknown") return "unknown";
  if (reason === "entity_type_pending") return "pending";
  return null;
}

/** The reader's own private notes about the namespace that pass the list's filter: the newest
 *  the first page carried, how many there are and the namespace that holds them. `unread`: the
 *  last read could not tell, so these are the ones of the read before. */
interface OwnNotes {
  rows: MemoryListEntry[];
  total: number;
  home: string;
  unread: boolean;
  /** What was asked, the total and the versions of `rows`, as text: a change to a note past
   *  `rows` leaves it as it was. */
  seen: string;
}
const NO_NOTES: OwnNotes = { rows: [], total: 0, home: "", unread: false, seen: "" };

/** Where the browsed rows on screen stand: their page and its size, the profile rows left out
 *  of it, its first row and the next page's. */
interface BrowsedAt {
  page: number;
  size: number;
  hiddenProfiles: number;
  first: MemoryListEntry | null;
  next: MemoryListEntry | null;
}

/**
 * The Memories list's server read: a page of the namespace, or, under a filter, its newest
 * 1,000 matches in one read, refreshed every 8 s. `retry` reads the first page again. A first
 * page carries the reader's private notes too (`notes`), and `showAllNotes` reads them past
 * the ones it carries.
 */
export function useMemoryListRead({
  identity,
  filter,
  filtered,
  page,
  pageSize,
  showDeleted,
  memoriesVersion,
}: {
  identity: Identity;
  filter: ListFilter;
  filtered: boolean;
  page: number;
  pageSize: number;
  showDeleted: boolean;
  memoriesVersion: number;
}) {
  const [entries, setEntries] = useState<MemoryListEntry[] | null>(null);
  // First-page read failure, shown inline with a Retry.
  const [loadError, setLoadError] = useState<{ text: string; requestId: string } | null>(null);
  // A filtered read the server cut short: the list says it shows the newest matches.
  const [truncated, setTruncated] = useState(false);
  // How many rows match a tag or agent filter on the server, when that count says more than
  // the rows read: the read was cut short (a viewer token reads fewer rows than asked) and
  // the server matched the tags as the page does. Otherwise the rows on screen are the count.
  const [serverMatches, setServerMatches] = useState<number | null>(null);
  // The status filter was answered by the server over the whole namespace (Pinned,
  // Conflicted, Undecided or Kept for you), not kept among the newest rows read.
  const [statusServed, setStatusServed] = useState(false);
  const [newRows, setNewRows] = useState<Set<string>>(new Set());
  // The rows the current read last painted: a refresh repaints when the answer lists other
  // rows than these, one of them at another version, or another order of them.
  const shownRows = useRef<MemoryListEntry[]>([]);
  // The filter whose answer the rows on the page were last painted from. A refresh's paint
  // sets it too, which `readFor` does not follow.
  const paintedFor = useRef<ListFilter | null>(null);
  // Values the list response did not carry (a server predating the preview
  // field), read back in ONE memory.bulk_get for the page instead of one
  // memory.get per card.
  const [bulkValues, setBulkValues] = useState<Map<string, unknown>>(new Map());
  const fetchOnceRef = useRef<(isFirst: boolean) => Promise<void>>(async () => {});
  // The list blanks only for a new namespace or view; a new page or filter keeps the
  // rows on screen (marked busy) until the next ones land, and the search keeps focus.
  const shownScope = useRef("");
  const [refreshing, setRefreshing] = useState(false);
  // The page and page size the browsed rows on screen were read as: the pager pages from
  // that page while it is still the size shown, so a second Next while a page reads asks
  // for the same page and the range says the rows under it.
  const [entriesAt, setEntriesAt] = useState<BrowsedAt>({
    page: 0,
    size: 0,
    hiddenProfiles: 0,
    first: null,
    next: null,
  });
  const [firstNotes, setFirstNotes] = useState(NO_NOTES);
  // What `firstNotes` was read for: a later page, which carries none, reads them again once a
  // write or a filter made them another read's.
  const notesFor = useRef<unknown[]>([]);
  const hasNotes = useRef(false);
  // Every note, read past the ones a first page carries, and the `seen` it was read for.
  const [all, setAll] = useState<{ of: string; rows: MemoryListEntry[] } | null>(null);
  // The namespace's total from browsed reads (the first and every refresh): a filter's count
  // is not it.
  const [browsedTotal, setBrowsedTotal] = useState<number | undefined>(undefined);
  // The filter the rows on screen were read for: until a read of the current one lands,
  // the old rows stay up and "nothing matches" is not said.
  const [readFor, setReadFor] = useState<ListFilter | null>(null);
  // The namespace (`org/namespace`) the rows on screen were read in: until a read there
  // lands, the rows are the last namespace's.
  const [listedIn, setListedIn] = useState("");
  // A filtered list's rows are its own once its read has answered.
  const filterRead = readFor !== null && sameFilter(readFor, filter);
  // A filtered list holds every match already: its pages and page size need no read.
  const readPage = filtered ? 0 : page;
  const readSize = filtered ? 0 : pageSize;

  useAbortableEffect(
    (signal, live) => {
      const scope = `${identity.org}/${identity.namespace}/${identity.agent}/${showDeleted}`;
      // The rows on the page were painted from this filter's answer, and stay up marked busy
      // while this read is on its way: a write started it.
      const kept =
        shownScope.current === scope &&
        paintedFor.current !== null &&
        sameFilter(paintedFor.current, filter) &&
        entries !== null &&
        loadError === null;
      // The rows on the page that were painted from this filter: the kept ones, then the ones
      // this read paints, and none once its first read failed. A noted answer is held over
      // them, and they keep the refs an answer could not read.
      let onPage: MemoryListEntry[] = kept ? entries : [];
      if (shownScope.current !== scope) {
        shownScope.current = scope;
        setEntries(null);
        setBrowsedTotal(undefined);
        setFirstNotes(NO_NOTES);
        setAll(null);
      } else {
        setRefreshing(true);
      }
      setBulkValues(new Map());
      shownRows.current = [];
      setNewRows(new Set());
      // The rows on the page from here on: what the next refresh compares its answer with,
      // and the filter they were read for.
      const paint = (rows: MemoryListEntry[]) => {
        shownRows.current = rows;
        onPage = rows;
        paintedFor.current = filter;
        setEntries(rows);
      };

      const fillMissingValues = async (rows: MemoryListEntry[]) => {
        const missing = rows.filter((e) => e.value === undefined).map((e) => e.memory_key);
        if (missing.length === 0) return;
        try {
          const b = await bulkGetMemories({ ...identity, agent: "*" }, missing, { signal });
          if (!live()) return;
          setBulkValues((prev) => {
            const next = new Map(prev);
            // By the row's own id: the one row bulk_get answers for a key may be a namesake's.
            for (const [k, d] of Object.entries(b.results)) {
              next.set(rowIdOf(identity.namespace, { ...d, memory_key: k }), d.value);
            }
            return next;
          });
        } catch {
          /* cards fall back to their own memory.get */
        }
      };

      // The namespace version the last full answer carried. The 8 s refresh sends it and
      // repaints only when it moved; an unchanged namespace answers in ~200 bytes with no
      // page, total or today.
      let knownVersion = "";
      let hiddenProfiles = 0;
      // The page shows a failed read: the next answer, a refresh's too, is painted as a first one.
      let failed = false;
      // The last answer was held: the next one is painted whatever it lists, a refresh's too,
      // and as a first one, so the rows show what a write changed.
      let owed = false;
      // The rows on the page were painted from an answer that could not read their
      // instruction-file refs: the next answer that read them is painted for every row. Until
      // then a refresh names no version: a list the server answers by version would say
      // "unchanged", with no row, until the namespace's next write.
      let refsOwed = false;
      const notesKey = [identity, memoriesVersion, showDeleted, filter];
      const notesOwed = () => notesKey.some((k, i) => k !== notesFor.current[i]);
      const request = listRequest(filter, showDeleted);
      const notesUnread = () => setFirstNotes((prev) => (prev.unread ? prev : { ...prev, unread: true }));
      // Every first page carries the notes, an unchanged one too. Rows that say the same keep
      // the ones on screen, so no card renders again.
      const takeNotes = (r: MemoryListResponse) => {
        if (r.degraded?.some((note) => note.includes("private_notes_unread"))) return notesUnread();
        notesFor.current = notesKey;
        const rows = notesOf(r);
        const total = r.private_total ?? 0;
        hasNotes.current = total > 0;
        const versions = rows.map((e) => [rowIdOf(identity.namespace, e), e.version_text]);
        const seen = JSON.stringify([request, total, versions]);
        const next = total > 0 ? { rows, total, home: r.private_namespace ?? "", unread: false, seen } : NO_NOTES;
        setFirstNotes((prev) => {
          if (prev.seen !== next.seen) return next;
          return prev.unread ? { ...prev, unread: false } : prev;
        });
      };
      const asked = { ...request, agent: filter.agent || undefined, signal };
      // The reads sent so far and the latest of them the page took: one that painted its rows
      // or was answered "unchanged". Of an ended list's answers that list no row with the
      // note, only the one that takes held rows off the page is taken (below). A refresh that
      // lands after a later read was taken lists the rows of before it: it is dropped, or a
      // slow read would put a row that left back on the page until the next refresh. A first
      // read is never dropped: a refresh that lands before it paints its rows and does not say
      // which filter they were read for.
      let sent = 0;
      let taken = 0;
      const fetchOnce = async (isFirst: boolean) => {
        const order = ++sent;
        const wanted = () => live() && (isFirst || order > taken);
        try {
          // Recently-deleted is a bounded 14-day grace set; fetch it in one shot
          // (no live-total pagination, which would be wrong for the deleted view).
          // A filtered list is one read of its newest 1,000 matches, with no pages.
          const paged = !showDeleted && !filtered;
          const lim = showDeleted ? 500 : filtered ? 1000 : readSize;
          const off = paged ? readPage * readSize : 0;
          // Asked again at each refresh until one answers, after which the reads still on their
          // way say nothing.
          if (off > 0 && notesOwed()) {
            void listMemories(identity, 1, asked).then(
              (r) => live() && notesOwed() && takeNotes(r),
              () => live() && notesOwed() && notesUnread(),
            );
          }
          const r = await listMemories(identity, lim, {
            ...asked,
            offset: off,
            peek: paged,
            known_version: isFirst || refsOwed ? undefined : knownVersion || undefined,
          });
          if (!wanted()) return;
          if (r.unchanged) {
            taken = Math.max(taken, order);
            if (off === 0) takeNotes(r);
            return;
          }
          // An ended list lists no row and carries the note in two states: the server could not
          // read which scopes ended, or it read them in a namespace of more scoped lines than
          // it reads and none of those ended. The first passes and the second is the list. Both
          // carry the same label, and the page does not read the reason beside it, which is
          // free text, not a contract. Over rows painted from this filter the page holds one such
          // answer and keeps what it shows, then paints the answer after it, the same one too.
          // A held answer is not taken: an earlier refresh still on its way says more of the
          // list. The one painted after it is taken, or that refresh would put back the rows it
          // takes off. With no such row on the page the answer goes the way of any other and is
          // not taken: an earlier refresh that lists rows says more than an empty list.
          const endsUnread =
            request.applies === "ended" &&
            r.entries.length === 0 &&
            (r.degraded ?? []).some((note) => note.includes("fact_scope_unverified"));
          const overRows = endsUnread && onPage.length > 0;
          if (overRows && !owed) {
            owed = true;
            if (isFirst) {
              setRefreshing(false);
              // A refresh may have painted the rows the hold keeps, and its paint says neither
              // what they were read for nor that no read failed.
              setReadFor(filter);
              setListedIn(`${identity.org}/${identity.namespace}`);
              setLoadError(null);
            }
            return;
          }
          // An answer that could not read the rows' instruction-file refs lists none.
          const refsUnread = (r.degraded ?? []).some((note) => note.includes("instruction_refs_unread"));
          // Fill before painting so a list without values never sends 100 cards to
          // their per-card fallback while the one bulk read is in flight.
          await fillMissingValues(r.entries);
          if (!wanted()) return;
          let next = r.bounds?.next ?? null;
          const holdsNotes = off === 0 ? !!r.private_total : hasNotes.current;
          // A viewer's page is capped at 100 rows, so a page of 100 brought no row after it.
          if (paged && !next && r.truncated && holdsNotes) {
            const after = await listMemories(identity, 1, { ...asked, offset: off + lim, include_profile: true });
            if (!wanted()) return;
            next = after.entries[0] ?? null;
          }
          if (!endsUnread || overRows) taken = Math.max(taken, order);
          // Known once nothing is left to read: were a read above to fail, the next refresh would
          // answer "unchanged" and the page keep its old rows.
          knownVersion = r.namespace_version ?? "";
          // The list's figures are the taken read's, as its rows are.
          setTruncated(filtered && r.truncated);
          if (filtered) {
            const ignored = r.ignored_args ?? [];
            // A replica a release behind names the field it does not know and lists every
            // row: the page then keeps the matching ones among the newest it read.
            const served =
              (filter.status === "pinned" && !ignored.includes("pinned_only")) ||
              (filter.status === "conflicted" && !ignored.includes("conflicted_only")) ||
              (filter.status === "undecided" && !ignored.includes("undecided_only")) ||
              (filter.status === "kept" && !ignored.includes("kept_only")) ||
              (INSTRUCTION_STATES[filter.status] !== undefined && !ignored.includes("instruction_state")) ||
              (APPLIES[filter.status] !== undefined && !ignored.includes("applies"));
            setStatusServed(served);
            const statusExact = filter.status === "live" || served;
            setServerMatches(r.truncated && statusExact && !ignored.includes("tags_every") ? r.total : null);
          }
          // The namespace's total follows every browsed answer, the 8 s refresh included.
          if (!filtered && !showDeleted) setBrowsedTotal(r.total);
          // With the rows below, so no note shows before the rows it stands among.
          if (off === 0) takeNotes(r);
          const at = {
            page: off / lim,
            size: lim,
            hiddenProfiles: r.hiddenProfiles ?? 0,
            first: r.bounds?.first ?? null,
            next,
          };
          const idOf = (e: MemoryListEntry) => rowIdOf(identity.namespace, e);
          // The answer's rows over the ones the page shows from this filter. A row that says
          // what it said keeps its object, so its card does not render again. Refs the answer
          // could not read are not refs that left: a row on the page keeps the ones it shows,
          // and is compared by the rest of what it says.
          const overShown = () => {
            const shown = new Map(onPage.map((e) => [idOf(e), e]));
            const said = (e: MemoryListEntry) => JSON.stringify(refsUnread ? { ...e, instruction_refs: undefined } : e);
            return r.entries.map((e) => {
              const was = shown.get(idOf(e));
              if (was === undefined) return e;
              if (said(was) === said(e)) return was;
              return refsUnread ? { ...e, instruction_refs: was.instruction_refs } : e;
            });
          };
          // A profile can displace the last card without adding a new visible row.
          if (isFirst || failed || owed || hiddenProfiles !== (r.hiddenProfiles ?? 0)) {
            failed = false;
            owed = false;
            refsOwed = refsUnread;
            hiddenProfiles = r.hiddenProfiles ?? 0;
            // As the answer lists them, but for the refs it could not read.
            paint(refsUnread ? overShown() : r.entries);
            setListedIn(`${identity.org}/${identity.namespace}`);
            setEntriesAt(at);
            setReadFor(filter);
            setLoadError(null);
            // Next comes back with the rows it read, not before them.
            setRefreshing(false);
          } else {
            // The rows on screen follow the rows the answer lists: one comes (another session
            // wrote it), one leaves with none in its place (a sync, a session that runs again,
            // a delete, a restore), one is at another version, or they stand in another order.
            // The same rows at the same versions in the same order set nothing, so no card
            // renders again.
            const before = shownRows.current;
            const beforeIds = before.map(idOf);
            const ids = r.entries.map(idOf);
            const known = new Set(beforeIds);
            const fresh = new Set(ids.filter((id) => !known.has(id)));
            const moved =
              (refsOwed && !refsUnread) ||
              ids.length !== beforeIds.length ||
              r.entries.some((e, i) => ids[i] !== beforeIds[i] || e.version_text !== before[i].version_text);
            if (moved) {
              // The repaint is of every row, as the answer says it.
              refsOwed = refsUnread;
              paint(overShown());
              setEntriesAt(at);
            }
            if (fresh.size > 0) {
              setNewRows((prev) => new Set([...prev, ...fresh]));
              // Clear the "new" highlight after 4s, unless the effect is left first. A timer
              // that fires drops its abort listener, so a long-lived poll does not pile them up.
              const cancel = () => clearTimeout(timer);
              const timer = setTimeout(() => {
                signal.removeEventListener("abort", cancel);
                setNewRows((prev) => {
                  const next = new Set(prev);
                  fresh.forEach((k) => next.delete(k));
                  return next;
                });
              }, 4000);
              signal.addEventListener("abort", cancel, { once: true });
            }
          }
        } catch (e) {
          if (!live()) return;
          // A server a release behind that knows `applies` but not "ended" refuses it (422):
          // like one that ignores `applies`, it cannot tell which memories ended.
          if (isFirst && filter.status === "scope_ended" && e instanceof ApiError && e.status === 422) {
            setRefreshing(false);
            setStatusServed(false);
            setTruncated(false);
            paint([]);
            setFirstNotes(NO_NOTES);
            setReadFor(filter);
            setLoadError(null);
            return;
          }
          if (isFirst) {
            failed = true;
            knownVersion = ""; // a refresh during a Retry may have set it, and "unchanged" brings no rows
            setRefreshing(false);
            // Say so inline — an empty list that is really a failed read looked like "no
            // memories yet".
            setLoadError({ text: humanizeError(e, { read: true }), requestId: errorRequestId(e) });
            // The list before this one may have been cut: no row of it is on the page.
            setTruncated(false);
            onPage = [];
            setEntries([]);
          }
        }
      };

      fetchOnceRef.current = fetchOnce;
      return fetchOnce(true);
    },
    [identity, readPage, readSize, memoriesVersion, showDeleted, filter],
  );
  // The 8 s refresh sleeps while the tab is hidden and catches up once on
  // return; it always runs the current effect's fetchOnce, so a response
  // for a superseded namespace/page is dropped by that effect's live().
  useVisiblePoll(() => {
    void fetchOnceRef.current(false);
  }, 8000);

  // The namespace whose notes were asked for past the ones a first page carries.
  const scopeKey = `${identity.org}/${identity.namespace}`;
  const [allFor, setAllFor] = useState("");
  const showAllNotes = useCallback(() => setAllFor(scopeKey), [scopeKey]);
  const moreNotes = firstNotes.total > firstNotes.rows.length;
  const allRead = all?.of === firstNotes.seen;
  useAbortableEffect(
    async (signal, live) => {
      const { home, seen } = firstNotes;
      if (allFor !== scopeKey || !moreNotes) return;
      const rows: MemoryListEntry[] = [];
      let done = false;
      try {
        for await (const page of listPages({ ...identity, namespace: home }, 1000, {
          ...listRequest(filter, showDeleted),
          include_profile: true, // as the first page's
          privateTo: identity.namespace,
          signal,
        })) {
          rows.push(...page.entries.map((e) => ({ ...e, namespace: home })));
          done = page.done;
        }
        if (!live()) return;
        if (done) return setAll({ of: seen, rows });
        toastErrorLine("Not all of your private notes were read.", null);
      } catch (e) {
        if (!live()) return;
        toastError("Not all of your private notes were read", e, { read: true });
      }
      setAll(null);
      setAllFor("");
    },
    // By what they say: a read that cannot tell leaves the notes as they are. A filter's
    // change reaches `seen` with the read it starts. A write here may be of a note `seen`
    // does not tell of; the rows on screen stay until the new ones land.
    [allFor, scopeKey, firstNotes.seen, memoriesVersion],
  );
  // No note shows without the rows it stands among: before their first read, or once it failed.
  const hasRows = entries !== null && (entries.length > 0 || loadError === null);
  // The full read is the later one, so its count is the one shown.
  const everyNote = moreNotes && allRead ? { ...firstNotes, rows: all.rows, total: all.rows.length } : firstNotes;
  const notes = hasRows ? everyNote : NO_NOTES;

  const retry = () => {
    setLoadError(null);
    setEntries(null);
    void fetchOnceRef.current(true);
  };

  return {
    entries,
    loadError,
    truncated,
    serverMatches,
    statusServed,
    newRows,
    bulkValues,
    refreshing,
    entriesAt,
    browsedTotal,
    filterRead,
    listedIn,
    notes,
    showAllNotes,
    readingAllNotes: allFor === scopeKey && moreNotes && !allRead,
    retry,
  };
}

/** The rows a list at another time shows of an entry: the fields of a card, with when the
 *  version was recorded. `verdict`, `withheld` and `since` come with every entry. */
const PAST_LIST_FIELDS = ["memory_key", "memory_type", "value", "agent", "user_id", "session_id", "recorded_at"];
/** The keys one page of a list at another time reduces. */
export const PAST_PAGE = 100;

/** An answer whose `coverage` has no `clock` is today's rows from a server that did not
 *  read the time fields: it is an error, never shown as the rows of then. */
export const LIST_NOT_ANSWERED =
  "The server did not answer for the time asked: its answer carries no coverage of that time. Nothing is shown; try again.";

/** What a list of the namespace at the chosen times answered so far. */
export type PastList =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | {
      state: "answered";
      entries: MemoryListEntry[];
      /** Of the last page read that was not complete; of the last page read while every
       *  page was. One incomplete page makes the rows on screen incomplete. */
      coverage: Coverage;
      /** The cursor of the next page; null after the last. */
      nextCursor: string | null;
      /** The last page read listed no entry: with a cursor, it ended at the keys a page
       *  reads without listing one, before the end of the namespace. */
      lastEmpty: boolean;
      /** The next page is being read. */
      more: boolean;
      /** Why the next page did not load; "" when it did or none was asked. */
      moreError: string;
    };

/**
 * The Memories list at another time: the first page of the namespace's keys in key order,
 * and each next page by its cursor when `loadMore` asks. It is read once and never polled:
 * every page of one list reads the record time of the first. `retry` reads the first page
 * again at the same times, after a read that failed.
 */
export function usePastMemoryList(
  identity: Identity,
  time: { knownAsOf: string | null; asOf: string | null },
): { list: PastList; loadMore: () => void; retry: () => void } {
  const [list, setList] = useState<PastList>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  const { knownAsOf, asOf } = time;
  // The read the rows on screen belong to: a page that lands for an earlier one is dropped.
  const readRef = useRef<{ signal: AbortSignal; live: () => boolean } | null>(null);
  const page = (signal: AbortSignal, cursor?: string) =>
    listMemories(identity, PAST_PAGE, {
      knownAsOf: knownAsOf ?? undefined,
      asOf: asOf ?? undefined,
      cursor,
      fields: PAST_LIST_FIELDS,
      previewChars: CARD_VALUE_CHARS,
      signal,
    });

  useAbortableEffect(
    async (signal, live) => {
      readRef.current = { signal, live };
      setList({ state: "loading" });
      try {
        const r = await page(signal);
        if (!live()) return;
        const coverage = pastCoverage(r.coverage);
        setList(
          coverage
            ? {
                state: "answered",
                entries: r.entries,
                coverage,
                nextCursor: r.next_cursor ?? null,
                lastEmpty: r.entries.length === 0,
                more: false,
                moreError: "",
              }
            : { state: "failed", message: LIST_NOT_ANSWERED },
        );
      } catch (e) {
        if (live()) setList({ state: "failed", message: humanizeError(e, { read: true }) });
      }
    },
    [identity, knownAsOf, asOf, attempt],
  );

  const loadMore = () => {
    const read = readRef.current;
    if (!read || list.state !== "answered" || !list.nextCursor || list.more) return;
    const cursor = list.nextCursor;
    setList({ ...list, more: true, moreError: "" });
    const settle = (next: (was: Extract<PastList, { state: "answered" }>) => PastList) => {
      if (!read.live()) return;
      setList((was) => (was.state === "answered" && was.nextCursor === cursor ? next(was) : was));
    };
    page(read.signal, cursor)
      .then((r) => {
        const coverage = pastCoverage(r.coverage);
        settle((was) =>
          coverage
            ? {
                ...was,
                entries: [...was.entries, ...r.entries],
                // A complete page does not make an earlier incomplete one complete.
                coverage: !was.coverage.complete && coverage.complete ? was.coverage : coverage,
                nextCursor: r.next_cursor ?? null,
                lastEmpty: r.entries.length === 0,
                more: false,
              }
            : { ...was, more: false, moreError: LIST_NOT_ANSWERED },
        );
      })
      .catch((e: unknown) => settle((was) => ({ ...was, more: false, moreError: humanizeError(e, { read: true }) })));
  };

  return { list, loadMore, retry: () => setAttempt((n) => n + 1) };
}
