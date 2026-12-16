import { type ReactNode, useCallback, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import type { DecisionCheckFlag, DecisionQuote } from "../../api";
import { listReviewQueue, type QueueQuote, type QueueRow, type ReviewQueueFilters } from "../../api/reviewQueue";
import { ConfirmationLabel, OriginBadge, SaidBy } from "../../components/DecisionTrust";
import { DecisionReviewActions } from "../../components/DecisionReviewActions";
import { TableSkeleton } from "../../components/Skeleton";
import { MarkedPieces, SpanMark } from "../../components/SpanMark";
import { Chip } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { codePointSlice, spanPieces } from "../../lib/discussion";
import { listTimeTitle, utcDate } from "../../lib/format";
import { actorName } from "../../lib/grantSubject";
import { useAbortableEffect } from "../../lib/hooks";
import { setViewParam, useIdentity } from "../../lib/state";
import { useUrlParam } from "../../lib/useUrlParam";

// The Review queue's Meetings and chat tab: the meeting and Slack decisions that wait for a
// person (decision.review_queue), newest meeting or conversation first, and in the Marked
// wrong view the decisions whose mark stands. Every filter is the server's: the list is never
// filtered here, so a page, its count and its cursor agree.

const PAGE = 20;
/** The default window, in days: the server's. */
export const WINDOW_DAYS = 30;

type View = "waiting" | "marked";
type Origin = "all" | "meeting" | "chat";

const VIEWS: { value: View; label: string }[] = [
  { value: "waiting", label: "Waiting" },
  { value: "marked", label: "Marked wrong" },
];
const ORIGINS: { value: Origin; label: string }[] = [
  { value: "all", label: "All" },
  { value: "meeting", label: "Meetings" },
  { value: "chat", label: "Slack" },
];

/** What the origin control picks the words of each empty state and chip by. */
const WORDS: Record<Origin, { mine: string; noneMine: string; none: string; noneMarked: string }> = {
  all: {
    mine: "From conversations I was in",
    noneMine: "Nothing from conversations you were in.",
    none: "No meeting or Slack decisions wait for review.",
    noneMarked: "No decision is marked wrong.",
  },
  meeting: {
    mine: "From meetings I attended",
    noneMine: "Nothing from meetings you attended.",
    none: "No meeting decisions wait for review.",
    noneMarked: "No meeting decision is marked wrong.",
  },
  chat: {
    mine: "From Slack conversations I was in",
    noneMine: "Nothing from Slack conversations you were in.",
    none: "No Slack decisions wait for review.",
    noneMarked: "No Slack decision is marked wrong.",
  },
};
export const MARKED_CAPTION =
  "Decisions marked wrong in a review, newest mark first, from meetings, Slack, documents and recorded decisions.";
export const ACTIONS_UNREAD =
  "Couldn't check which reviews you may make on some of these decisions. Reload to try again.";
const ACTIONS_UNREAD_NOTES = ["decision_trust: item_facts_unread", "decision_trust: roles_unread"];
const OLDER_CHIP = `Include older than ${WINDOW_DAYS} days`;

interface Listed {
  rows: QueueRow[];
  cursor: string;
  olderTotal: number;
  total: number;
  degraded: string[];
}

/** The Meetings and chat tab. `probe` is the tab's count (`limit: 1`, default filters): its
 *  participant count turns the participant filter on, and "N others wait" is its total
 *  less that count. */
export function DiscussionReviewPanel({ probe }: { probe: { total: number; participant_items: number } }) {
  const identity = useIdentity();
  const sourceUri = useUrlParam("source_uri") ?? "";
  const memoryKey = useUrlParam("key") ?? "";
  const [view, setView] = useState<View>("waiting");
  const [origin, setOrigin] = useState<Origin>("all");
  const [mine, setMine] = useState(probe.participant_items > 0);
  const [withFlags, setWithFlags] = useState(false);
  const [needsEvidence, setNeedsEvidence] = useState(false);
  const [older, setOlder] = useState(false);
  const [listed, setListed] = useState<Listed | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [more, setMore] = useState(false);
  const marked = view === "marked";
  // One item or one decision, from a link: every date, so it is there whatever its date.
  const pinned = sourceUri !== "" || memoryKey !== "";

  const filters = useCallback(
    (): ReviewQueueFilters => ({
      origin: origin === "all" ? undefined : origin,
      markedWrong: marked || undefined,
      memoryKey: memoryKey || undefined,
      ...(marked
        ? {}
        : {
            participantMine: mine && !pinned,
            hasCheckFlags: withFlags || undefined,
            needsEvidence: needsEvidence || undefined,
            sourceUri: sourceUri || undefined,
            windowDays: older || pinned ? 0 : undefined,
          }),
      limit: PAGE,
    }),
    [origin, marked, memoryKey, mine, pinned, withFlags, needsEvidence, sourceUri, older],
  );

  useAbortableEffect(
    (signal, live) => {
      setListed(null);
      setError(null);
      listReviewQueue(identity, filters(), { signal })
        .then((p) => {
          if (!live()) return;
          setListed({
            rows: p.rows,
            cursor: p.next_cursor,
            olderTotal: p.older_total,
            total: p.total,
            degraded: p.degraded ?? [],
          });
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, identity.namespace, filters, reload],
  );

  const loadMore = () => {
    if (!listed?.cursor || more) return;
    setMore(true);
    listReviewQueue(identity, { ...filters(), cursor: listed.cursor })
      .then((p) =>
        setListed((held) =>
          held
            ? {
                ...held,
                rows: [...held.rows, ...p.rows],
                cursor: p.next_cursor,
                degraded: [...new Set([...held.degraded, ...(p.degraded ?? [])])],
              }
            : held,
        ),
      )
      .catch((e) => setError(e))
      .finally(() => setMore(false));
  };

  const words = WORDS[origin];
  const others = probe.total - probe.participant_items;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <ButtonGroup
          aria-label="View"
          options={VIEWS}
          selected={view}
          onClick={(v) => setView(v === "marked" ? "marked" : "waiting")}
        />
        <ButtonGroup
          aria-label="Origin"
          options={ORIGINS}
          selected={origin}
          onClick={(v) => setOrigin(ORIGINS.find((o) => o.value === v)?.value ?? "all")}
        />
      </div>
      {pinned && (
        <div className="flex flex-wrap items-center gap-2">
          <Chip
            label={pinLabel(sourceUri, listed?.rows[0])}
            onRemove={() => {
              setViewParam("source_uri", null);
              setViewParam("key", null);
            }}
            removeLabel="Show every decision"
          />
        </div>
      )}
      {marked ? (
        <p className="m-0 text-sm text-text-muted">{MARKED_CAPTION}</p>
      ) : (
        !pinned && (
          <fieldset className="m-0 flex min-w-0 flex-wrap items-center gap-2 border-0 p-0">
            <legend className="sr-only">Filters</legend>
            <Chip label={words.mine} selected={mine} onClick={() => setMine(!mine)} />
            <Chip label="With check flags" selected={withFlags} onClick={() => setWithFlags(!withFlags)} />
            <Chip label="Needs evidence" selected={needsEvidence} onClick={() => setNeedsEvidence(!needsEvidence)} />
            <Chip label={OLDER_CHIP} selected={older} onClick={() => setOlder(!older)} />
          </fieldset>
        )
      )}
      {error !== null && (
        <ListState
          kind="error"
          things="the decisions that wait for review"
          error={error}
          onRetry={() => setReload((n) => n + 1)}
        />
      )}
      {error === null && listed === null && <TableSkeleton label="Loading decisions" />}
      {error === null && listed !== null && (
        <>
          {listed.degraded.some((n) => ACTIONS_UNREAD_NOTES.some((note) => n.startsWith(note))) && (
            <p className="m-0 text-sm text-text-muted">{ACTIONS_UNREAD}</p>
          )}
          {listed.rows.length === 0 ? (
            <EmptyLine
              text={
                marked
                  ? words.noneMarked
                  : mine && !pinned
                    ? words.noneMine
                    : listed.olderTotal > 0 && !older
                      ? `None from the last ${WINDOW_DAYS} days. ${listed.olderTotal} older decision${listed.olderTotal === 1 ? " waits" : "s wait"}.`
                      : words.none
              }
              action={
                marked
                  ? null
                  : mine && !pinned
                    ? others > 0
                      ? {
                          label: "Show all",
                          lead: `${others} other${others === 1 ? "" : "s"} wait.`,
                          run: () => setMine(false),
                        }
                      : null
                    : listed.olderTotal > 0 && !older
                      ? { label: "Show older", run: () => setOlder(true) }
                      : null
              }
            />
          ) : (
            <ul className="m-0 list-none space-y-3 p-0">
              {listed.rows.map((row) => (
                <QueueRowView
                  key={row.memory_id}
                  row={row}
                  marked={marked}
                  degraded={listed.degraded}
                  onReviewed={() => setReload((n) => n + 1)}
                />
              ))}
            </ul>
          )}
          {listed.cursor && (
            <Button type="secondary" htmlType="button" disabled={more} onClick={loadMore}>
              Load more
            </Button>
          )}
        </>
      )}
    </div>
  );
}

function pinLabel(sourceUri: string, first: QueueRow | undefined): string {
  if (!sourceUri) return "One decision";
  const title = first?.item.title || sourceUri;
  return first?.origin === "chat" ? `One Slack conversation: ${title}` : `One meeting: ${title}`;
}

function EmptyLine({
  text,
  action,
}: {
  text: string;
  action: { label: string; lead?: string; run: () => void } | null;
}) {
  return (
    <p className="m-0 flex flex-wrap items-center gap-2 text-sm text-text-muted">
      <span>{action?.lead ? `${text} ${action.lead}` : text}</span>
      {action && (
        <Button type="secondary" htmlType="button" onClick={action.run}>
          {action.label}
        </Button>
      )}
    </p>
  );
}

/** One decision: where it came from and when, its outcome, the quote with the turns around
 *  it, its confirmation and the review actions it offers the caller. */
function QueueRowView({
  row,
  marked,
  degraded,
  onReviewed,
}: {
  row: QueueRow;
  marked: boolean;
  degraded: string[];
  onReviewed: () => void;
}) {
  const identity = useIdentity();
  const mark = row.confirmation.marked_wrong;
  const when = marked ? (mark?.at ?? null) : row.item.item_time;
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
      <p className="m-0 mt-2 text-sm font-medium [overflow-wrap:anywhere]">{row.outcome}</p>
      {row.quote && <QuoteView row={row} quote={row.quote} />}
      <MoreQuotes row={row} marked={marked} />
      <div className="mt-2 flex flex-wrap gap-1">
        {/* A marked row's head line names its marker: its head is rejected. */}
        <ConfirmationLabel
          origin={row.origin}
          confirmation={row.confirmation}
          status={marked ? "rejected" : null}
          degraded={degraded}
        />
      </div>
      <DecisionReviewActions
        compact
        org={identity.org}
        namespace={row.namespace}
        memoryId={row.memory_id}
        memoryKey={row.memory_key}
        origin={row.origin}
        status={marked ? "rejected" : null}
        contentSha256={row.content_sha256}
        fields={row}
        onReviewed={onReviewed}
      />
    </li>
  );
}

/** The words a flagged span's hidden note says: "check flag: number", with ", may be Rusk"
 *  when a flag on it names a suggestion. */
export function flagNote(flags: DecisionCheckFlag[]): string {
  const kind = flags[0]?.category === "term_near" ? "term" : (flags[0]?.category ?? "word");
  const suggestion = flags.find((f) => f.suggestion)?.suggestion;
  return `check flag: ${kind}${suggestion ? `, may be ${suggestion}` : ""}`;
}

/** The quote's words, each check-flag span marked in a span the flag's chip names
 *  (`flag-<memory_id>-<index>`), each low-confidence span marked elsewhere; the turns before
 *  and after it dimmed; then who said it and its link. */
function QuoteView({ row, quote }: { row: QueueRow; quote: QueueQuote }) {
  const length = Array.from(quote.text).length;
  const flags = row.check_flags.filter((f) => f.field === "quote" && f.quote_index === 0);
  const ranges = [...new Map(flags.map((f) => [`${f.char_start}:${f.char_end}`, f])).values()]
    .filter((f) => f.char_start < f.char_end && f.char_end <= length)
    .sort((a, b) => a.char_start - b.char_start);
  const parts: ReactNode[] = [];
  let at = 0;
  ranges.forEach((f, index) => {
    if (f.char_start < at) return;
    if (f.char_start > at)
      parts.push(
        <MarkedPieces key={`t${at}`} pieces={spanPieces(quote.text, at, f.char_start, quote.low_confidence_spans)} />,
      );
    const on = flags.filter((g) => g.char_start === f.char_start && g.char_end === f.char_end);
    parts.push(
      <span key={`f${index}`} id={`flag-${row.memory_id}-${index}`}>
        <SpanMark note={flagNote(on)}>{codePointSlice(quote.text, f.char_start, f.char_end)}</SpanMark>
      </span>,
    );
    at = f.char_end;
  });
  if (at < length)
    parts.push(<MarkedPieces key={`t${at}`} pieces={spanPieces(quote.text, at, length, quote.low_confidence_spans)} />);
  return (
    <figure className="m-0 mt-2 text-sm">
      {quote.turn_before && <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{quote.turn_before}</p>}
      <blockquote className="m-0 my-1 border-l-2 border-border pl-3 [overflow-wrap:anywhere]">{parts}</blockquote>
      {quote.turn_after && <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{quote.turn_after}</p>}
      <SaidBy quote={quote} origin={row.origin} />
    </figure>
  );
}

/** "Show 3 more quotes": reads this row alone with its other quotes, so the list's filters
 *  and cursor stay as they are. */
function MoreQuotes({ row, marked }: { row: QueueRow; marked: boolean }) {
  const identity = useIdentity();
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
        listReviewQueue(identity, marked ? { ...one, markedWrong: true } : { ...one, windowDays: 0 })
          .then((p) => setQuotes(p.rows[0]?.more_quotes ?? []))
          .catch(() => setQuotes([]))
          .finally(() => setBusy(false));
      }}
    >
      {n === 1 ? "Show 1 more quote" : `Show ${n} more quotes`}
    </Button>
  );
}
