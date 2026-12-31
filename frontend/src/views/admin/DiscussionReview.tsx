import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { ApiError, type DecisionQuote } from "../../api";
import type { WorklistEntry } from "../../api/assistant";
import {
  DECISION_ENTRY_KINDS,
  type DecisionEntries,
  listDecisionEntries,
  listReviewQueue,
  ORPHANED_KIND,
  type QueueQuote,
  type QueueRow,
  type ReturnedOut,
  type ReviewQueueFilters,
  type ReviewQueuePage,
  UNADMITTED_KIND,
} from "../../api/reviewQueue";
import { accessRefused, decisionCheckFailed, type ReviewWork } from "../../api/reviewWork";
import {
  CheckFlagChips,
  ConfirmationLabel,
  type FilteredKind,
  isFilteredKind,
  OriginBadge,
  QuoteWords,
  SaidBy,
  useQuoteIds,
} from "../../components/DecisionTrust";
import { DecisionPeople } from "../../components/DecisionPeople";
import { DecisionReviewActions } from "../../components/DecisionReviewActions";
import { TableSkeleton } from "../../components/Skeleton";
import { Chip } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { toastError } from "../../components/Toast";
import { type FlagSpan, flagSpans } from "../../lib/checkFlags";
import { ORIGIN_WORDS, type MinedOrigin } from "../../lib/decisionWords";
import { listTimeTitle, SENSITIVE_LABEL, utcDate } from "../../lib/format";
import { actorName } from "../../lib/grantSubject";
import { useAbortableEffect } from "../../lib/hooks";
import { oneOf } from "../../lib/oneOf";
import { setViewParam, useIdentity, useStore } from "../../lib/state";
import { SAMPLE_OF, type CollectionScope, useSampleScope, useSuitesReason } from "../../lib/suitesPlace";
import { usePageTab } from "../../lib/usePageTab";
import { useUrlParam } from "../../lib/useUrlParam";
import type { LabelItem } from "../../api/decisionStrata";
import { DecisionSampleMode } from "./DecisionSample";
import { OrphanedEntry } from "./OrphanedDecisions";

// The Review queue's Decisions tab: the decisions that wait for a person
// (decision.review_queue), mined from meetings, chats, email threads, issues and documents
// or recorded with an owner no person confirmed, newest said first, each shown by what it
// waits for; above them, for an admin, the collection's decisions no one can read, with
// their Delete…, and the people who left with open decisions they own; and in the
// Marked wrong view the decisions whose mark stands. Every filter is the server's: the list
// is never filtered here, so a page, its count and its cursor agree. Its Sample mode is a
// decision sample's precision half (DecisionSample.tsx), whose decisions open as this tab's
// rows while they wait and in the memory drawer once they no longer do.

const PAGE = 20;
/** The default window, in days: the server's. */
export const WINDOW_DAYS = 30;

type View = "waiting" | "marked";
type Origin = "all" | MinedOrigin;

const VIEWS: { value: View; label: string }[] = [
  { value: "waiting", label: "Waiting" },
  { value: "marked", label: "Marked wrong" },
];
const ORIGINS: { value: Origin; label: string }[] = [
  { value: "all", label: "All" },
  { value: "meeting", label: "Meetings" },
  { value: "chat", label: "Chat" },
  { value: "email", label: "Email" },
  { value: "issue", label: "Issues" },
  { value: "document", label: "Documents" },
];

/** What the origin control picks the words of each empty state by; `loom review list`
 *  prints the same lines. */
const WORDS: Record<Origin, { noneMine: string; none: string; noneMarked: string }> = {
  all: {
    noneMine: "Nothing you took part in, own or confirmed.",
    none: "No decisions wait for review.",
    noneMarked: "No decision is marked wrong.",
  },
  meeting: {
    noneMine: "Nothing from meetings you attended, own or confirmed.",
    none: "No meeting decisions wait for review.",
    noneMarked: "No meeting decision is marked wrong.",
  },
  chat: {
    noneMine: "Nothing from conversations you took part in, own or confirmed.",
    none: "No chat decisions wait for review.",
    noneMarked: "No chat decision is marked wrong.",
  },
  email: {
    noneMine: "Nothing from email threads you took part in, own or confirmed.",
    none: "No email decisions wait for review.",
    noneMarked: "No email decision is marked wrong.",
  },
  issue: {
    noneMine: "Nothing from issues you took part in, own or confirmed.",
    none: "No issue decisions wait for review.",
    noneMarked: "No issue decision is marked wrong.",
  },
  document: {
    noneMine: "Nothing from documents you own or confirmed.",
    none: "No document decisions wait for review.",
    noneMarked: "No document decision is marked wrong.",
  },
};
export const MINE_CHIP = "Decisions I took part in, own or confirmed";
export const MARKED_CAPTION =
  "Decisions marked wrong in a review, newest mark first, from every origin and from recorded decisions.";
/** The kind filters the address may hold, one for each kind the tab lists only under its own
 *  filter, each as its removable chip, and the empty line of its list. */
const KIND_FILTERS: Record<FilteredKind, { chip: string; none: string }> = {
  owner_inactive: { chip: "Owner left", none: "No open decisions have an owner who left." },
  owner_unadmitted: {
    chip: "Owner lost access",
    none: "No private decisions have an owner who lost access.",
  },
};
/** An empty page with a next one: the rows it read hold none to show, and more may follow. */
export const NONE_IN_PART = "None in this part of the list. Load more to read on.";
export const SHOW_OWNER_LEFT = "Show decisions whose owner left";
export const SHOW_UNADMITTED = "Show decisions whose owner lost access";
/** The label of a decision no person its item's list admits may review: every review is
 *  refused `no_reviewer`. */
export const NO_REVIEWER_LABEL = "No eligible reviewer";
export const ACTIONS_UNREAD = "Loom couldn't check which decisions you can review. Choose Retry checks to try again.";
const ROLES_UNREAD = "decision_trust: roles_unread";
const ACTIONS_UNREAD_NOTES = ["decision_trust: item_facts_unread", "decision_trust: rederiving_unread", ROLES_UNREAD];

function actionsUnread(notes: string[] | undefined) {
  return notes?.some((n) => ACTIONS_UNREAD_NOTES.some((note) => n.startsWith(note)));
}

const ACCESS_WARNING = "Some ownership and access checks are unavailable.";

// A failed identity lookup can omit a decision even when the caller has a matching person key.
function queueWarning(notes: string[] | undefined) {
  if (notes?.some((note) => note.startsWith("decision_people: person_unread")))
    return "Loom couldn't check some names or contact details. Your list may be incomplete.";
  if (notes?.some((note) => note.startsWith("decision_trust: owners_unread")))
    return "Loom couldn't check whether some decision owners still belong to this namespace.";
  if (decisionCheckFailed(notes) || actionsUnread(notes)) return ACCESS_WARNING;
  return "";
}

function overReviewLimit(notes: string[] | undefined) {
  return !!notes?.some((note) => note.startsWith("decision_trust: review_records_over_cap"));
}

const countFailed = (note: string) => note.startsWith("decision_trust: reviewer_count_unread");

function queueCount(page: ReviewQueuePage) {
  return {
    total: page.total,
    participant_items: page.participant_items,
    empty: !(page.total || page.older_total || page.next_cursor || page.no_reviewer_count),
    warning: queueWarning(page.degraded) || (page.degraded?.some(countFailed) ? ACCESS_WARNING : ""),
    overLimit: overReviewLimit(page.degraded),
  };
}

interface QueueCount {
  total: number;
  participant_items: number;
  warning?: string;
  overLimit?: boolean;
}
const OLDER_CHIP = `Include older than ${WINDOW_DAYS} days`;
const NO_ENTRIES: DecisionEntries = { entries: [], more: 0 };

/** Whether the Review queue's counts (`work`) leave the decision entries to be read: not
 *  while each entry kind is hidden from the caller's role or counted at none, and yes while
 *  a count is not known. */
export function entriesWait(work: ReviewWork | "failed" | undefined): boolean {
  if (work === undefined || work === "failed") return true;
  return DECISION_ENTRY_KINDS.some((kind) => {
    const count = work.counts[kind];
    return !work.hidden.includes(kind) && (count === undefined || count.n > 0 || count.capped);
  });
}

interface Listed {
  pages: number;
  rows: QueueRow[];
  cursor: string;
  olderTotal: number;
  total: number;
  degraded: string[];
  /** The first page's count of private decisions no one their item admits may review, sent
   *  to an admin of the collection only. */
  noReviewer: number;
  /** Whether that count is a floor. */
  noReviewerCapped: boolean;
}

function appendPage(previous: Listed | null, page: ReviewQueuePage): Listed {
  return {
    pages: (previous?.pages ?? 0) + 1,
    rows: previous ? [...previous.rows, ...page.rows] : page.rows,
    cursor: page.next_cursor,
    olderTotal: previous?.olderTotal ?? page.older_total,
    total: previous?.total ?? page.total,
    degraded: [...new Set([...(previous?.degraded ?? []), ...(page.degraded ?? [])])],
    noReviewer: previous?.noReviewer ?? page.no_reviewer_count ?? 0,
    noReviewerCapped: previous?.noReviewerCapped ?? page.no_reviewer_capped ?? false,
  };
}

export const MEETINGS_UNAVAILABLE = "Available once every Loom replica runs this version.";

/** The key of the address that opens the tab in Sample mode (`?decisions_mode=sample`). */
export const DECISIONS_MODE = "decisions_mode";
const MODES = [
  { value: "queue", label: "Queue" },
  { value: "sample", label: "Sample" },
] as const;
const MODE_IDS = MODES.map((m) => m.value);

/** The Decisions tab, in one of two modes: Queue, the decisions that wait for a person,
 *  read on the header's namespace; Sample, a namespace's decision sample, read on the shared
 *  collection `sample_of` names, else the header's namespace. Sample is unavailable to a
 *  role that cannot label there. Switching to Queue drops `sample_of`. */
export function DiscussionReviewTab({ marked, onReviewed }: { marked?: boolean; onReviewed?: () => void }) {
  const scope = useSampleScope();
  const reason = useSuitesReason("knowledge.suites.decision_label", scope);
  const reasonId = useId();
  const [mode, setMode] = usePageTab(MODE_IDS, "queue", DECISIONS_MODE);
  // A `?sample_of=` that names no shared collection leaves the address: the mode reads the
  // picked namespace.
  const of = useUrlParam(SAMPLE_OF);
  useEffect(() => {
    if (of !== null && scope.collection === null) setViewParam(SAMPLE_OF, null);
  }, [of, scope.collection]);
  const pick = (value: string) => {
    const next = oneOf(MODE_IDS, value);
    if (next === null || next === mode || (next === "sample" && reason)) return;
    // The queue reads the header's namespace.
    if (next === "queue") setViewParam(SAMPLE_OF, null);
    setMode(next);
  };
  return (
    <div className="space-y-4">
      <div>
        <ButtonGroup
          aria-label="Decisions"
          options={MODES.map((m) =>
            m.value === "sample" && reason
              ? { ...m, "aria-disabled": true, "data-unavailable": "group", "aria-describedby": reasonId }
              : m,
          )}
          selected={mode}
          onClick={pick}
        />
        {reason && (
          <p id={reasonId} className="m-0 mt-1 text-xs text-text-muted">
            Sample is unavailable. {reason}
          </p>
        )}
      </div>
      {mode === "sample" ? (
        <DecisionSampleMode
          render={(item, sampleScope, reviewed) => (
            <SampledDecision
              item={item}
              scope={sampleScope}
              onReviewed={() => {
                reviewed();
                onReviewed?.();
              }}
            />
          )}
        />
      ) : (
        <QueueMode marked={marked} onReviewed={onReviewed} />
      )}
    </div>
  );
}

/** Queue mode: its count read first (`limit: 1`, default filters), then the list, and the
 *  count read again after each review. A fleet mid-upgrade (503 OVERLOADED) shows the tab
 *  closed. Browse opens Marked wrong only if Waiting has no entries, older results,
 *  further pages or private decisions without a reviewer. */
function QueueMode({ marked, onReviewed }: { marked?: boolean; onReviewed?: () => void }) {
  const identity = useIdentity();
  const [reviews, setReviews] = useState(0);
  const [probe, setProbe] = useState<(QueueCount & { empty: boolean }) | { denied: unknown } | "unavailable" | null>(
    null,
  );
  useAbortableEffect(
    (signal, live) => {
      listReviewQueue(identity, { limit: 1 }, { signal })
        .then((p) => {
          if (!live()) return;
          setProbe(queueCount(p));
        })
        .catch((e) => {
          if (!live()) return;
          if (accessRefused(e)) {
            setProbe({ denied: e });
            return;
          }
          const unavailable = e instanceof ApiError && e.status === 503 && e.code === "OVERLOADED";
          setProbe(
            unavailable ? "unavailable" : { total: 0, participant_items: 0, empty: false, warning: ACCESS_WARNING },
          );
        });
    },
    [identity.org, identity.namespace, reviews],
  );
  if (probe === "unavailable") return <p className="m-0 text-sm text-text-muted">{MEETINGS_UNAVAILABLE}</p>;
  if (probe === null) return <TableSkeleton label="Loading decisions" />;
  if ("denied" in probe)
    return (
      <ListState
        kind="error"
        things="the decisions that wait for review"
        error={probe.denied}
        onRetry={() => {
          setProbe(null);
          setReviews((n) => n + 1);
        }}
      />
    );
  return (
    <DiscussionReviewPanel
      probe={probe}
      marked={marked && probe.empty && !probe.warning && !probe.overLimit}
      onReviewed={(count) => {
        if (count) setProbe(queueCount(count));
        else setReviews((n) => n + 1);
        onReviewed?.();
      }}
    />
  );
}

/** The Decisions tab's list. `probe` is the tab's count: its participant count turns the
 *  participant filter on, and "N others wait" is its total less that count. `onReviewed`
 *  follows each review made here, so the count is read again. */
export function DiscussionReviewPanel({
  probe,
  marked: openMarked = false,
  onReviewed,
}: {
  probe: QueueCount;
  marked?: boolean;
  onReviewed?: (count?: ReviewQueuePage) => void;
}) {
  const identity = useIdentity();
  const sourceUri = useUrlParam("source_uri") ?? "";
  const memoryKey = useUrlParam("key") ?? "";
  const kindParam = useUrlParam("kind") ?? "";
  const kind = isFilteredKind(kindParam) ? kindParam : undefined;
  const [view, setView] = useState<View>(openMarked ? "marked" : "waiting");
  const [origin, setOrigin] = useState<Origin>("all");
  // A kind filter lists every such decision, whoever took part: it opens with the
  // participant filter off.
  const [mine, setMine] = useState(probe.participant_items > 0 && !kind);
  const [withFlags, setWithFlags] = useState(false);
  const [needsEvidence, setNeedsEvidence] = useState(false);
  const [older, setOlder] = useState(false);
  const [listed, setListed] = useState<Listed | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [more, setMore] = useState(false);
  const [entries, setEntries] = useState<DecisionEntries | null>(null);
  // Reviews made here: the entries are read again, fresh, after each.
  const [reviews, setReviews] = useState(0);
  // The worklist read that lists the entries counts every kind: it is made only while the
  // Review queue's counts, read again after each review, say an entry waits.
  const entriesWaiting = useStore((s) => entriesWait(s.reviewWork[`${identity.org}/${identity.namespace}`]));
  // Every page uses the current list’s signal. A filter change aborts them all.
  const listSignal = useRef<AbortSignal | null>(null);
  const marked = view === "marked";
  // One item or one decision, from a link: every date, so it is there whatever its date.
  const pinned = sourceUri !== "" || memoryKey !== "";
  // A pin is the address, rewritten in place, which draws nothing: its change draws the tab.
  const [, setPins] = useState(0);
  const pin = (uri: string | null, key: string | null) => {
    setViewParam("source_uri", uri);
    setViewParam("key", key);
    setPins((n) => n + 1);
  };
  const filterKind = (k: FilteredKind | null) => {
    setViewParam("kind", k);
    if (k) setMine(false);
    setPins((n) => n + 1);
  };

  const filters = useCallback(
    (): ReviewQueueFilters => ({
      origin: origin === "all" ? undefined : origin,
      markedWrong: marked || undefined,
      memoryKey: memoryKey || undefined,
      ...(marked
        ? {}
        : {
            kind,
            participantMine: mine && !pinned,
            hasCheckFlags: withFlags || undefined,
            needsEvidence: needsEvidence || undefined,
            sourceUri: sourceUri || undefined,
            windowDays: older || pinned ? 0 : undefined,
          }),
      limit: PAGE,
    }),
    [origin, marked, memoryKey, kind, mine, pinned, withFlags, needsEvidence, sourceUri, older],
  );

  // Read ownership and access checks above the main list. One failed check still
  // leaves the others and the queue itself available.
  const denied = accessRefused(error);
  const entriesShow = entriesWaiting && !marked && !kind && !pinned && !denied;
  const ownerSignal = useRef<AbortSignal | null>(null);
  const [readingOwners, setReadingOwners] = useState(false);
  const readOwners = useCallback(
    async (signal: AbortSignal, fresh: boolean) => {
      if (signal.aborted) return;
      setReadingOwners(true);
      try {
        const next = await listDecisionEntries(identity, { fresh, signal });
        if (!signal.aborted) setEntries(next);
      } catch (e) {
        // Preserve completed checks on a transient failure, never on a refusal.
        if (!signal.aborted)
          setEntries((prev) => ({ ...(accessRefused(e) ? NO_ENTRIES : (prev ?? NO_ENTRIES)), unavailable: true }));
      } finally {
        if (!signal.aborted) setReadingOwners(false);
      }
    },
    [identity],
  );
  useAbortableEffect(
    (signal) => {
      ownerSignal.current = signal;
      setEntries(null);
      setReadingOwners(false);
      if (entriesShow) void readOwners(signal, reviews > 0);
    },
    [readOwners, reviews, entriesShow],
  );

  useAbortableEffect(
    (signal, live) => {
      listSignal.current = signal;
      setListed(null);
      setError(null);
      setMore(false);
      listReviewQueue(identity, filters(), { signal })
        .then((p) => {
          if (!live()) return;
          setListed(appendPage(null, p));
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, identity.namespace, filters, reload],
  );

  const readPages = async (mode: "next" | "retry" | "count") => {
    const signal = listSignal.current;
    if (!listed || !signal || signal.aborted || more || (mode === "next" && !listed.cursor)) return;
    setMore(true);
    try {
      // The admin count is the same for every date and source. Its failure never
      // changes which decisions the list holds or where the next page starts.
      if (mode === "count") {
        const count = await listReviewQueue(identity, { limit: 1 }, { signal });
        if (signal.aborted) return;
        // Without the admin role check the server can return zero for a count it skipped.
        if (count.degraded?.some((note) => note.startsWith(ROLES_UNREAD))) {
          onReviewed?.(count);
          return;
        }
        setListed({
          ...listed,
          noReviewer: count.no_reviewer_count ?? 0,
          noReviewerCapped: count.no_reviewer_capped ?? false,
          degraded: [
            ...listed.degraded.filter((note) => !countFailed(note)),
            ...(count.degraded ?? []).filter(countFailed),
          ],
        });
        onReviewed?.(count);
        return;
      }
      // A retry must cover every page that contributed a warning. Follow the new
      // cursors and keep the current rows until the whole read succeeds.
      let held: Listed | null = mode === "next" ? listed : null;
      const limit = mode === "next" ? 1 : listed.pages;
      for (let i = 0; i < limit; i++) {
        const page = await listReviewQueue(identity, { ...filters(), cursor: held?.cursor }, { signal });
        if (signal.aborted) return;
        held = appendPage(held, page);
        if (!held.cursor) break;
      }
      setListed(held);
    } catch (e) {
      if (signal.aborted) return;
      if (accessRefused(e)) {
        setListed(null);
        setError(e);
      } else {
        const title =
          mode === "next"
            ? "Couldn't load more decisions"
            : mode === "count"
              ? "Couldn't refresh the reviewer count"
              : "Couldn't recheck decisions";
        toastError(title, e, { read: true });
      }
    } finally {
      if (!signal.aborted) setMore(false);
    }
  };
  const reviewed = () => {
    setReload((n) => n + 1);
    setReviews((n) => n + 1);
    onReviewed?.();
  };
  // The collection's one orphaned entry and its one entry of private decisions whose owner
  // can no longer read them, apart from the people who left.
  const checks = entries ?? NO_ENTRIES;
  const listWarning = queueWarning(listed?.degraded);
  const countMissing = listed?.degraded.some(countFailed);
  // The initial count decides which tab opens. A narrower list has its own checks.
  const general = !marked && !pinned && !kind && origin === "all" && !mine && !withFlags && !needsEvidence && !older;
  const warning =
    listWarning ||
    (countMissing && ACCESS_WARNING) ||
    (general && probe.warning) ||
    (entriesShow && checks.unavailable && ACCESS_WARNING);
  const overLimit = overReviewLimit(listed?.degraded) || (general && probe.overLimit);
  const orphaned = checks.entries.find((e) => e.kind === ORPHANED_KIND);
  const unadmitted = checks.entries.find((e) => e.kind === UNADMITTED_KIND);
  const ownersLeftListed = {
    ...checks,
    entries: checks.entries.filter((e) => e.kind !== ORPHANED_KIND && e.kind !== UNADMITTED_KIND),
  };
  const hasChecks = entriesShow && (!entries || entries.unavailable || entries.entries.length > 0);
  // A row opened by its key offers every decision of the item it came from, at every date.
  const showAll = memoryKey && !sourceUri && !marked ? (uri: string) => pin(uri, null) : null;

  const words = WORDS[origin];
  const explained = hasChecks || !!listed?.noReviewer;
  const none =
    pinned || withFlags || needsEvidence || (origin !== "all" && explained)
      ? "No decisions match these filters."
      : explained
        ? null
        : words.none;
  const others = probe.warning || probe.overLimit ? 0 : probe.total - probe.participant_items;
  // A failed check leaves the positive counts and their links usable.
  const mineOnly = mine && !pinned;
  const earlier = listed && listed.olderTotal > 0 && !older && !kind;
  const failure = error !== null && (
    <ListState
      kind="error"
      things="the decisions that wait for review"
      error={error}
      onRetry={() => {
        setReload((n) => n + 1);
        if (denied) onReviewed?.();
      }}
    />
  );
  if (denied) return failure;
  const emptyText =
    warning || overLimit
      ? null
      : marked
        ? words.noneMarked
        : mineOnly
          ? words.noneMine
          : kind
            ? KIND_FILTERS[kind].none
            : earlier
              ? `None from the last ${WINDOW_DAYS} days.`
              : none;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <ButtonGroup
          aria-label="View"
          options={VIEWS}
          selected={view}
          onClick={(v) => {
            // Marked wrong lists by the mark, every item at once: an item's filter and a kind
            // filter go.
            if (v === "marked") {
              setViewParam("source_uri", null);
              setViewParam("kind", null);
            }
            setView(v === "marked" ? "marked" : "waiting");
          }}
        />
        <ButtonGroup
          aria-label="Origin"
          options={ORIGINS}
          selected={origin}
          onClick={(v) => setOrigin(ORIGINS.find((o) => o.value === v)?.value ?? "all")}
        />
      </div>
      {(pinned || (kind && !marked)) && (
        <div className="flex flex-wrap items-center gap-2">
          {pinned && (
            <Chip
              label={pinLabel(sourceUri, listed?.rows[0])}
              onRemove={() => pin(null, null)}
              removeLabel="Show every decision"
            />
          )}
          {kind && !marked && (
            <Chip
              label={KIND_FILTERS[kind].chip}
              onRemove={() => filterKind(null)}
              removeLabel="Show every decision that waits"
            />
          )}
        </div>
      )}
      {overLimit && (
        <p role="status" className="m-0 text-sm">
          Loom left out decisions with too many review records.
        </p>
      )}
      {warning && (
        <div role="alert" className="flex flex-wrap items-center gap-2 text-sm">
          <span>{warning}</span>
          <Button
            type="secondary"
            htmlType="button"
            disabled={more || readingOwners}
            onClick={() => {
              if (entriesShow && checks.unavailable && ownerSignal.current) void readOwners(ownerSignal.current, true);
              if (countMissing && !listWarning) {
                void readPages("count");
                return;
              }
              if (listWarning) void readPages("retry");
              onReviewed?.();
            }}
          >
            Retry checks
          </Button>
        </div>
      )}
      {entriesShow && orphaned && (
        <OrphanedEntry
          entry={orphaned}
          scope={identity}
          onDone={() => {
            setReviews((n) => n + 1);
            onReviewed?.();
          }}
        />
      )}
      {entriesShow && ownersLeftListed.entries.length > 0 && (
        <OwnerLeftEntries listed={ownersLeftListed} onShow={() => filterKind("owner_inactive")} />
      )}
      {entriesShow && unadmitted && (
        <p className="m-0 flex flex-wrap items-center gap-2 text-sm">
          <span>{unadmittedLine(unadmitted)}</span>
          <Button type="secondary" htmlType="button" onClick={() => filterKind("owner_unadmitted")}>
            {SHOW_UNADMITTED}
          </Button>
        </p>
      )}
      {marked ? (
        <p className="m-0 text-sm text-text-muted">{MARKED_CAPTION}</p>
      ) : (
        !pinned && (
          <fieldset className="m-0 flex min-w-0 flex-wrap items-center gap-2 border-0 p-0">
            <legend className="sr-only">Filters</legend>
            <Chip label={MINE_CHIP} selected={mine} onClick={() => setMine(!mine)} />
            <Chip label="With check flags" selected={withFlags} onClick={() => setWithFlags(!withFlags)} />
            <Chip label="Needs evidence" selected={needsEvidence} onClick={() => setNeedsEvidence(!needsEvidence)} />
            <Chip label={OLDER_CHIP} selected={older} onClick={() => setOlder(!older)} />
          </fieldset>
        )
      )}
      {failure}
      {error === null && listed === null && <TableSkeleton label="Loading decisions" />}
      {error === null && listed !== null && (
        <>
          {listed.rows.length > 0 && actionsUnread(listed.degraded) && (
            <p className="m-0 text-sm text-text-muted">{ACTIONS_UNREAD}</p>
          )}
          {listed.noReviewer > 0 && (
            <p className="m-0 text-sm text-text-muted">{noReviewerLine(listed.noReviewer, listed.noReviewerCapped)}</p>
          )}
          {listed.rows.length === 0 ? (
            <EmptyLine
              text={listed.cursor ? NONE_IN_PART : emptyText}
              action={
                marked || listed.cursor
                  ? null
                  : mineOnly
                    ? others > 0
                      ? {
                          label: "Show all",
                          lead: `${others} other${others === 1 ? "" : "s"} wait.`,
                          run: () => setMine(false),
                        }
                      : null
                    : earlier
                      ? {
                          label: "Show older",
                          lead: `${listed.olderTotal} older decision${listed.olderTotal === 1 ? " waits" : "s wait"}.`,
                          run: () => setOlder(true),
                        }
                      : null
              }
            />
          ) : (
            <ul className="m-0 list-none space-y-3 p-0">
              {listed.rows.map((row) => (
                <QueueRowView
                  key={row.memory_id}
                  row={row}
                  scope={identity}
                  marked={marked}
                  degraded={listed.degraded}
                  onReviewed={reviewed}
                  onShowAll={showAll}
                />
              ))}
            </ul>
          )}
          {listed.cursor && (
            <Button type="secondary" htmlType="button" disabled={more} onClick={() => void readPages("next")}>
              Load more
            </Button>
          )}
        </>
      )}
    </div>
  );
}

/** "Show all from Weekly planning": the item the row came from by its title, or by what it
 *  is when its title cannot be read. */
export function showAllLabel(row: QueueRow): string {
  return `Show all from ${row.item.title || ORIGIN_WORDS[row.origin].item}`;
}

/** "One meeting: Weekly planning" for an item's pin, by what its first row came from; "One
 *  source" before a row says what it is. */
function pinLabel(sourceUri: string, first: QueueRow | undefined): string {
  if (!sourceUri) return "One decision";
  const title = first?.item.title || sourceUri;
  return `${first ? ORIGIN_WORDS[first.origin].one : "One source"}: ${title}`;
}

/** "Dana Lee left. 3 open decisions they own need a new owner.", from a worklist entry whose
 *  label is the person. */
export function ownerLeftLine(e: WorklistEntry): string {
  const n = e.open_count;
  if (n === undefined) return `${e.label} left. Open decisions they own need a new owner.`;
  return n === 1
    ? `${e.label} left. 1 open decision they own needs a new owner.`
    : `${e.label} left. ${n} open decisions they own need a new owner.`;
}

/** "2 private decisions have an owner who can no longer read them.", from the collection's
 *  `decision_owner_unadmitted` entry; "At least 2 …" when its count is a floor (`capped`). */
export function unadmittedLine(e: WorklistEntry): string {
  const n = e.open_count;
  if (n === undefined) return "Private decisions have an owner who can no longer read them.";
  const floor = e.state === "capped" ? "At least " : "";
  return n === 1
    ? `${floor}1 private decision has an owner who can no longer read it.`
    : `${floor}${n} private decisions have an owner who can no longer read them.`;
}

/** The admin count covers every date and source, even with a filter applied. */
export function noReviewerLine(n: number, capped = false): string {
  const floor = capped ? "At least " : "";
  const lead =
    n === 1 ? "1 private decision has no eligible reviewer." : `${n} private decisions have no eligible reviewer.`;
  return `${floor}${lead} This count includes all dates and sources. Check that a namespace writer, an admin or a verified participant in the original discussion can read both the source item and the namespace.`;
}

/** "3 more people who left own open decisions.", for the entries past the list's limit. */
export const moreOwnersLine = (n: number) =>
  n === 1 ? "1 more person who left owns open decisions." : `${n} more people who left own open decisions.`;

/** The people who left with open decisions they own, those past the limit counted, then the
 *  one filter that lists every such decision, each naming its owner. */
function OwnerLeftEntries({ listed, onShow }: { listed: DecisionEntries; onShow: () => void }) {
  return (
    <div className="space-y-2">
      <ul className="m-0 list-none space-y-1 p-0 text-sm">
        {listed.entries.map((e) => (
          <li key={`${e.label}:${e.target_key}`}>{ownerLeftLine(e)}</li>
        ))}
        {listed.more > 0 && <li className="text-text-muted">{moreOwnersLine(listed.more)}</li>}
      </ul>
      <Button type="secondary" htmlType="button" onClick={onShow}>
        {SHOW_OWNER_LEFT}
      </Button>
    </div>
  );
}

function EmptyLine({
  text,
  action,
}: {
  text: string | null;
  action: { label: string; lead: string; run: () => void } | null;
}) {
  if (!text && !action) return null;
  return (
    <p className="m-0 flex flex-wrap items-center gap-2 text-sm text-text-muted">
      <span>{[text, action?.lead].filter(Boolean).join(" ")}</span>
      {action && (
        <Button type="secondary" htmlType="button" onClick={action.run}>
          {action.label}
        </Button>
      )}
    </p>
  );
}

/** One decision: where it came from and when, its outcome, the quote with the turns around
 *  it, its people, what it waits for (`kind`), its confirmation and the review actions it
 *  offers the caller, with a pending proposed revision's Accept… and Decline…. `scope` is
 *  the one its list was read with. */
function QueueRowView({
  row,
  scope,
  marked,
  degraded,
  onReviewed,
  onShowAll,
}: {
  row: QueueRow;
  scope: { org: string; namespace: string };
  marked: boolean;
  degraded: string[];
  onReviewed: () => void;
  onShowAll: ((sourceUri: string) => void) | null;
}) {
  const inspect = useStore((s) => s.inspect);
  const mark = row.confirmation.marked_wrong;
  const when = marked ? (mark?.at ?? null) : row.item.item_time;
  const uri = row.item.source_uri;
  const ids = useQuoteIds(row.memory_id);
  const spans = row.quote && row.sensitivity !== "high" ? flagSpans(ids.flags, row.check_flags, row.quote) : [];
  // A row is shown as its first kind: an unconfirmed decision whose owner left is listed
  // as unconfirmed, and still names the owner who left.
  const ownerLeft = !!row.kinds?.includes("owner_inactive");
  // A private decision whose owner its item's list no longer admits names that owner too.
  const ownerUnadmitted = !!row.kinds?.includes("owner_unadmitted");
  const noReviewer = Object.values(row.review_refusals).includes("no_reviewer");
  return (
    <li className="rounded border border-border p-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        <OriginBadge origin={row.origin} />
        {row.item.title && <span>{row.item.title}</span>}
        {when && (
          <time dateTime={when}>
            {marked && mark ? `Marked wrong by ${actorName(mark.actor)} · ` : ""}
            {utcDate(when)}
            <span className="sr-only"> ({listTimeTitle(when)})</span>
          </time>
        )}
      </div>
      {row.sensitivity === "high" ? (
        // The list leaves a sensitive decision's text out; its drawer reads it, audited,
        // with the review actions that name its content.
        <Button
          type="empty"
          htmlType="button"
          className="mt-2"
          onClick={() => inspect(row.memory_key, { namespace: row.namespace })}
        >
          {SENSITIVE_LABEL}
        </Button>
      ) : (
        <p className="m-0 mt-2 text-sm font-medium [overflow-wrap:anywhere]">{row.outcome}</p>
      )}
      {/* A sensitive decision's quote holds its words: the list serves who said it and when. */}
      {row.quote &&
        (row.sensitivity === "high" ? (
          <SaidBy quote={row.quote} origin={row.origin} />
        ) : (
          <QuoteView row={row} quote={row.quote} spans={spans} quoteId={ids.quote} />
        ))}
      <CheckFlagChips flags={row.check_flags} spans={spans} quoteId={ids.quote} />
      <MoreQuotes row={row} scope={scope} marked={marked} />
      {onShowAll && uri && (
        <Button type="secondary" htmlType="button" className="mt-2" onClick={() => onShowAll(uri)}>
          {showAllLabel(row)}
        </Button>
      )}
      {row.kinds?.includes("returned") && row.returned && (
        <p className="m-0 mt-2 text-sm font-medium">{returnedLine(row.returned)}</p>
      )}
      {ownerLeft && row.owner && <p className="m-0 mt-2 text-sm font-medium">{`Owner left: ${row.owner}`}</p>}
      {ownerUnadmitted && row.owner && (
        <p className="m-0 mt-2 text-sm font-medium">{`${row.owner} can no longer read this decision.`}</p>
      )}
      <DecisionPeople people={row} degraded={degraded} leads={!!row.kinds?.includes("people_lead")} />
      <div className="mt-2 flex flex-wrap gap-1">
        {/* A marked row's head line names its marker: its head is rejected. */}
        <ConfirmationLabel
          origin={row.origin}
          confirmation={row.confirmation}
          status={marked ? "rejected" : null}
          degraded={degraded}
        />
        {noReviewer && <span className="text-xs text-text-muted">{NO_REVIEWER_LABEL}</span>}
      </div>
      <DecisionReviewActions
        compact
        org={scope.org}
        namespace={row.namespace}
        memoryId={row.memory_id}
        memoryKey={row.memory_key}
        origin={row.origin}
        status={marked ? "rejected" : null}
        contentSha256={row.content_sha256}
        fields={row}
        revision={row.proposed_revision ?? null}
        revisionMasked={row.sensitivity === "high"}
        editFocus={ownerLeft || ownerUnadmitted ? "owner" : undefined}
        onReviewed={onReviewed}
      />
    </li>
  );
}

/** What a `returned` row says: a version kept by you, by the person named or for another
 *  reason was re-derived, and its kept text moved where only its document's readers see it. */
export function returnedLine(returned: ReturnedOut): string {
  const rederived = "was re-derived from the collection's other sources.";
  if (returned.by_you)
    return `A version you confirmed ${rederived} Your confirmed text moved to a decision only its document's readers see.`;
  if (returned.confirmed_by)
    return `A version ${actorName(returned.confirmed_by)} confirmed ${rederived} The confirmed text moved to a decision only its document's readers see.`;
  return `A kept version ${rederived} The kept text moved to a decision only its document's readers see.`;
}

/** The quote's words (in `quoteId`), each check-flag span marked in the wrapper its chip
 *  names (`flagSpans`), each low-confidence span marked elsewhere; the turns before and
 *  after it dimmed; then who said it and its link. */
function QuoteView({
  row,
  quote,
  spans,
  quoteId,
}: {
  row: QueueRow;
  quote: QueueQuote;
  spans: FlagSpan[];
  quoteId: string;
}) {
  return (
    <figure className="m-0 mt-2 text-sm">
      {quote.turn_before && <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{quote.turn_before}</p>}
      <blockquote id={quoteId} className="m-0 my-1 border-l-2 border-border pl-3 [overflow-wrap:anywhere]">
        <QuoteWords text={quote.text} spans={spans} lowConfidence={quote.low_confidence_spans} />
      </blockquote>
      {quote.turn_after && <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{quote.turn_after}</p>}
      <SaidBy quote={quote} origin={row.origin} />
    </figure>
  );
}

/** "Show 3 more quotes": reads this row alone with its other quotes, on the scope its list
 *  was read with, so the list's filters and cursor stay as they are. */
function MoreQuotes({
  row,
  scope,
  marked,
}: {
  row: QueueRow;
  scope: { org: string; namespace: string };
  marked: boolean;
}) {
  const [quotes, setQuotes] = useState<DecisionQuote[] | null>(null);
  const [busy, setBusy] = useState(false);
  const n = row.more_quotes_count;
  if (n === 0) return null;
  if (quotes)
    return (
      <ul className="m-0 mt-2 list-none space-y-2 p-0 text-sm">
        {quotes.map((q, i) => (
          <li key={i} className="border-l-2 border-border pl-3">
            <span className="[overflow-wrap:anywhere]">{q.text}</span>
            <SaidBy quote={q} origin={row.origin} />
          </li>
        ))}
      </ul>
    );
  return (
    <Button
      type="empty"
      htmlType="button"
      disabled={busy}
      onClick={() => {
        setBusy(true);
        const one = { memoryKey: row.memory_key, includeQuotes: true, limit: 1 };
        listReviewQueue(scope, marked ? { ...one, markedWrong: true } : { ...one, windowDays: 0 })
          .then((p) => setQuotes(p.rows[0]?.more_quotes ?? []))
          .catch(() => setQuotes([]))
          .finally(() => setBusy(false));
      }}
    >
      {n === 1 ? "Show 1 more quote" : `Show ${n} more quotes`}
    </Button>
  );
}

/** A sampled decision in Sample mode: **Open decision** reads it as the tab's own row, by
 *  its key at every date on the mode's scope, with its review actions; the queue lists
 *  every origin a sample draws from. A decision the queue does not list (one that no longer
 *  waits) opens in the memory drawer, which offers the same review actions. A review made
 *  in the row calls `onReviewed`, which reads the sample again and the tab's counts; the
 *  mode reads the sample again after a drawer's write. */
function SampledDecision({
  item,
  scope,
  onReviewed,
}: {
  item: LabelItem;
  scope: CollectionScope;
  onReviewed: () => void;
}) {
  const inspect = useStore((s) => s.inspect);
  const [read, setRead] = useState<{ row: QueueRow; degraded: string[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const inDrawer = () => inspect(item.memory_key, { agent: "*", namespace: scope.namespace });
  const open = () => {
    setBusy(true);
    listReviewQueue(scope, { memoryKey: item.memory_key, windowDays: 0, limit: 1 })
      .then((p) => {
        const row = p.rows[0];
        if (row) setRead({ row, degraded: p.degraded ?? [] });
        else inDrawer();
      })
      .catch((e) => toastError("Couldn't open the decision", e, { read: true }))
      .finally(() => setBusy(false));
  };
  if (read === null)
    return (
      <Button type="secondary" htmlType="button" className="mt-2" disabled={busy} onClick={open}>
        Open decision
      </Button>
    );
  return (
    <ul className="m-0 mt-2 list-none p-0">
      <QueueRowView
        row={read.row}
        scope={scope}
        marked={false}
        degraded={read.degraded}
        onReviewed={onReviewed}
        onShowAll={null}
      />
    </ul>
  );
}
