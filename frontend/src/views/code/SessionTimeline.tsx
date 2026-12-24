/**
 * SessionTimelinePage — one coding-agent session in order, at the Repositories address
 * `?session=<id>[&compare=<id>][&hours=<n>][&show=code|memory]`: each code call the session
 * made, each local read or search its code hook checked and each answer that served it a
 * memory, with what the session cost. The Agent use tab's session list, a run's replay and a
 * session's id in Usage open it, with a way back. The code steps come a page at a time and the
 * receipt (the memory steps and the cost) whole; they are two reads, and one that fails or is
 * late leaves the other on screen. The person's calls that named no session are a lane of their
 * own, never merged into the steps, counted or compared. Compare marks what only one of two
 * sessions touched. The server decides which steps the caller sees and whose query text it
 * reads; the page draws what it answers.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { isAuthDisabled, type CodeRepoSummary } from "../../api";
import {
  codeAgentSessions,
  codeSessionTimeline,
  TIMELINE_DEFAULT_HOURS,
  TIMELINE_MAX_HOURS,
  type AgentSessionRow,
  type CodeSessionTimeline,
  type CompareBlock,
  type TimelineStep,
} from "../../api/agentUse";
import { sessionReceipt, type MemoryRead, type SessionReceipt } from "../../api/session";
import { CopyButton } from "../../components/CopyButton";
import { EmptyState } from "../../components/EmptyState";
import { NameBadge } from "../../components/AgentBadge";
import { ScopeBadge } from "../../components/ScopeBadge";
import { RowSkeleton } from "../../components/Skeleton";
import {
  Alert,
  Chip,
  fieldError,
  ListRow,
  Loading,
  LoadingSkeleton,
  PageHeader,
  SectionHeading,
} from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { PageContainer } from "../../layout/PageContainer";
import { elapsedText, usedCode } from "../../lib/agentUse";
import { clientLabel, EMPTY_WORDS } from "../../lib/agentUseWords";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, hoursSince, listTime } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { parseChTime } from "../../lib/chTime";
import { isOpAbsent } from "../../lib/opAbsent";
import { readBackLabel } from "../../lib/place";
import { isSessionId } from "../../lib/sessionId";
import {
  coverageLines,
  memoriesServed,
  namesSession,
  noMemoryLine,
  sessionClient,
  SESSIONLESS,
  silentLine,
  TRUNCATED,
} from "../../lib/sessionWords";
import { setViewParam, urlParam, useStore } from "../../lib/state";
import {
  codeKey,
  firstReads,
  mergeSteps,
  rowKey,
  rowTime,
  secondOf,
  sharedSeconds,
  type Row,
} from "../../lib/timelineMerge";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { useRowNav } from "../../lib/useRowNav";
import { MemoryStepRow } from "./MemoryStepRow";
import { ReadFailed, SessionCost } from "./SessionCost";
import { TimelineStepRow } from "./TimelineStepRow";

const PAGE = "Repositories";
/** The names each side of a compare lists before "Show all". */
const NAMES_SHOWN = 10;
/** The window the compare dialog lists sessions of, in days. */
const COMPARE_DAYS = 28;
/** How long the list waits for the later of the two reads before it shows the other. */
const LATE_MS = 1000;
/** The most steps, and the most memories, that are read of one session. */
const READ_MAX = 5000;
/** The memory steps drawn at first, and those each press under the list adds, as a page of code
 *  steps does. Not `useShowMore`: the same list grows by pages of code steps. */
const READS_DRAWN = 200;
/** Stable empty lists, for the memos over the two reads. */
const NO_STEPS: TimelineStep[] = [];
const NO_READS: MemoryRead[] = [];

/** A session id cut to fit a label. */
const short = (id: string) => id.slice(0, 12);

/** The compared session the address names: a session id other than this one, else none. */
function comparedWith(id: string | null, session: string): string | null {
  return isSessionId(id) && id !== session ? id : null;
}

/** The hours the address names, within what the timeline reads. */
function windowHours(hours: string | null): number {
  const h = Math.trunc(Number(hours));
  return h > 0 ? Math.min(h, TIMELINE_MAX_HOURS) : TIMELINE_DEFAULT_HOURS;
}

/** A window of hours in words: "36 hours", "2 days"; past 48 hours whole days, rounded down so
 *  that nothing recorded "in the last 39 days" stays true of a window of 937 hours. */
function windowWords(hours: number): string {
  if (hours <= 48 && hours % 24 !== 0) return `${fmtInt(hours)} hour${hours === 1 ? "" : "s"}`;
  const days = Math.floor(hours / 24);
  return `${fmtInt(days)} day${days === 1 ? "" : "s"}`;
}

/** The kind of step the list shows. */
type Kind = "all" | "code" | "memory";

/** The kind the address names; null when it names none. */
const kindShown = (show: string | null): Kind | null => (show === "code" || show === "memory" ? show : null);

const counted = (n: number, one: string, many = `${one}s`): string => `${fmtInt(n)} ${n === 1 ? one : many}`;

/** The earlier of the two reads' starts, or the later of their ends; null without either. */
function outer(a: string | null, b: string | null, later: boolean): string | null {
  if (!a || !b) return a || b;
  const aFirst = (parseChTime(a)?.getTime() ?? 0) <= (parseChTime(b)?.getTime() ?? 0);
  return aFirst === later ? b : a;
}

/** The halves of a receipt that are there, in words; "" for neither. */
const halves = (reads: unknown, cost: unknown): string =>
  [reads && "the memory steps", cost && "the cost"].filter(Boolean).join(" and ");

/** A read of the receipt that came without a half: the half on screen from the read before
 *  stays, with what describes it (the times it spans, what the memory reads may lack), and is
 *  named. */
function withLastRead(answer: SessionReceipt, had: SessionReceipt | null): [SessionReceipt, stale: string] {
  if (!had || answer.empty_reason) return [answer, ""];
  const reads = !answer.reads && !!had.reads;
  const cost = !answer.cost && !!had.cost;
  if (!reads && !cost) return [answer, ""];
  return [
    {
      ...answer,
      first_ts: outer(answer.first_ts, had.first_ts, false),
      last_ts: outer(answer.last_ts, had.last_ts, true),
      ...(reads && { reads: had.reads, totals: had.totals, coverage: had.coverage }),
      ...(cost && { cost: had.cost }),
    },
    halves(reads, cost),
  ];
}

/** The code answer on screen, with the read it answers and the steps of every page loaded. */
interface Shown {
  key: string;
  data: CodeSessionTimeline;
  steps: TimelineStep[];
  next: string;
}

/** The rows open in one list, by their names. */
function useOpenRows(): {
  open: ReadonlySet<string>;
  toggle: (key: string) => void;
  show: (key: string) => void;
  /** A new first page: a code step's name is its place, which is another step's now. A memory
   *  step's name is its own, so it stays open. */
  closeCode: () => void;
} {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const toggle = useCallback((key: string) => {
    setOpen((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  }, []);
  const show = useCallback((key: string) => setOpen((prev) => (prev.has(key) ? prev : new Set(prev).add(key))), []);
  const closeCode = useCallback(() => setOpen((prev) => new Set([...prev].filter((key) => !key.startsWith("c")))), []);
  return { open, toggle, show, closeCode };
}

/** Holds the first row on screen where it is while rows land above it: `mark` is called
 *  before the state that adds them, and answers that row. Safari does not anchor a scroll by
 *  itself. */
function useHeldPlace(list: RefObject<HTMLElement | null>): () => Element | null {
  const held = useRef<{ row: Element; top: number } | null>(null);
  useLayoutEffect(() => {
    const was = held.current;
    held.current = null;
    const main = document.getElementById("main");
    if (was?.row.isConnected && main) main.scrollTop += was.row.getBoundingClientRect().top - was.top;
  });
  return useCallback(() => {
    const top = document.getElementById("main")?.getBoundingClientRect().top ?? 0;
    const row = [...(list.current?.children ?? [])].find((r) => r.getBoundingClientRect().bottom > top);
    held.current = row ? { row, top: row.getBoundingClientRect().top } : null;
    return row ?? null;
  }, [list]);
}

export function SessionTimelinePage({
  org,
  session,
  repos,
}: {
  org: string;
  session: string;
  /** The Repositories page's rows, which name each step's branch; null until read. */
  repos: readonly CodeRepoSummary[] | null;
}) {
  const navigate = useStore((s) => s.navigate);
  // The compared session and the window are the address's; changing them rewrites the entry.
  const [compare, setCompareState] = useState(() => comparedWith(urlParam("compare"), session));
  const [hours, setHoursState] = useState(() => windowHours(urlParam("hours")));
  const [show, setShowState] = useState(() => kindShown(urlParam("show")));
  const [codeReads, setCodeReads] = useState(0);
  const [shown, setShown] = useState<Shown | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<unknown>(null);
  const [picking, setPicking] = useState(false);
  const [laneOpen, setLaneOpen] = useState(false);
  // The receipt is its own read, with its own failure and its own Try again.
  const [receiptReads, setReceiptReads] = useState(0);
  const [receipt, setReceipt] = useState<SessionReceipt | null>(null);
  // The window it covers.
  const receiptHours = useRef(hours);
  const [receiptError, setReceiptError] = useState<unknown>(null);
  // The half on screen that the last read of the receipt came without.
  const [stale, setStale] = useState("");
  // While the receipt is read, a half that is missing is on its way.
  const [reading, setReading] = useState(true);
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  // Whether the list still waits for the later of the first two answers.
  const [waiting, setWaiting] = useState(true);
  const [landed, setLanded] = useState("");
  // How many memory steps may be drawn after `readerAt`: the time of the row the reader was at
  // when they landed late, else empty, which is the start of the list.
  const [readsDrawn, setReadsDrawn] = useState(READS_DRAWN);
  const [readerAt, setReaderAt] = useState("");
  // The time up to which the memory steps on screen stay when code steps land late.
  const [stays, setStays] = useState("");
  const { open: opened, toggle: toggleStep, show: openStep, closeCode: closeSteps } = useOpenRows();
  const { open: laneOpened, toggle: toggleLaneStep, closeCode: closeLaneSteps } = useOpenRows();
  const key = `${session}\n${compare ?? ""}\n${hours}`;
  const keyRef = useRef(key);
  keyRef.current = key;
  const stepsList = useRef<HTMLDivElement | null>(null);
  const holdPlace = useHeldPlace(stepsList);
  const stepsNav = useRowNav();
  const laneNav = useRowNav();

  const setCompare = (id: string | null) => {
    setCompareState(id);
    setViewParam("compare", id);
  };
  const setHours = (h: number) => {
    setHoursState(h);
    setViewParam("hours", String(h));
  };
  const setShow = (kind: Kind) => {
    setShowState(kind);
    setReaderAt("");
    setStays("");
    setViewParam("show", kind === "all" ? null : kind);
  };

  // Rows that land move nothing the reader is at, and those of a half that was late or failed
  // are said. Late code steps take no row off the list. Late memory steps can be thousands: all
  // those before the last row the reader is at (an open one, the focused one or the first on
  // screen) are drawn, and after it as many as at first, so that the rows below it stay under
  // it. `listed` is the list on screen, null before it shows.
  const listed = useRef<{ rows: Row[]; opened: ReadonlySet<string>; kind: Kind } | null>(null);
  const land = (half: "code" | "memory", steps: number, first: boolean) => {
    const top = holdPlace();
    if (!first || listed.current === null) return;
    const { rows, opened, kind } = listed.current;
    const at = [...(stepsList.current?.children ?? [])].map((el) => el === top || el.contains(document.activeElement));
    const last = rows.filter((row, i) => half === "code" || at[i] || opened.has(rowKey(row))).at(-1);
    (half === "code" ? setStays : setReaderAt)(last ? rowTime(last) : "");
    if (steps > 0 && (kind === "all" || kind === half)) setLanded(`${counted(steps, `${half} step`)} added.`);
  };

  // A change of the compared session or the window reads page 1 again; the answer on screen
  // stays, busy, until it lands, and one for a read the page has left is dropped.
  useAbortableEffect(
    (signal, live) => {
      setLoading(true);
      setError(null);
      setMoreError(null);
      setLoadingMore(false);
      return codeSessionTimeline(
        { org, session_id: session, compare_with: compare ?? "", since_hours: hours },
        { signal },
      ).then(
        (data) => {
          if (!live()) return;
          land("code", data.steps.length, shown === null);
          setShown({ key, data, steps: data.steps, next: data.next_cursor });
          closeSteps();
          closeLaneSteps();
          setLoading(false);
        },
        (e: unknown) => {
          if (!live()) return;
          setError(e);
          setLoading(false);
        },
      );
    },
    [org, key, codeReads],
  );

  const receiptAbsent = receipt === null && isOpAbsent(receiptError);
  // A change made in the drawer (`memoriesVersion`) reads the receipt again: a memory it
  // changed reads "changed since". The answer on screen stays until the new one lands.
  useAbortableEffect(
    (signal, live) => {
      // What the last read failed at or lacked is on its way again. A server without the op
      // stays one without it, or each read would draw the toggle and the cost.
      if (!receiptAbsent) setReceiptError(null);
      setStale("");
      setReading(true);
      // What a read that fails or lacks a half leaves on screen: nothing of another window, whose
      // steps would pass for all of this one's.
      const had = receiptHours.current === hours ? receipt : null;
      return sessionReceipt({ org, session_id: session, since_hours: hours }, { signal }).then(
        (answer) => {
          if (!live()) return;
          land("memory", answer.reads?.length ?? 0, !receipt?.reads);
          const [whole, lacked] = withLastRead(answer, had);
          setReceipt(whole);
          receiptHours.current = hours;
          setStale(lacked);
          setReceiptError(null);
          setReading(false);
        },
        (e: unknown) => {
          if (!live()) return;
          setReceipt(had);
          setReceiptError(e);
          setReading(false);
        },
      );
    },
    [org, session, hours, receiptReads, memoriesVersion],
  );

  const steps = shown?.steps ?? NO_STEPS;
  // Whether the answer on screen is of the read the address names. While another read is under
  // way, or after it failed, it is of a read the page has left: its cursor is bound to that
  // read's compare and window, so it offers no Load more, and it marks no compare.
  const current = shown?.key === key;
  const more = current && !!shown?.next;

  const codeAbsent = shown === null && isOpAbsent(error);
  // Nothing records code steps here, so none is late, failed or none.
  const codeOff = codeAbsent || shown?.data.empty_reason === "trace_log_off";
  const reads = receipt?.reads ?? NO_READS;
  const kind: Kind = (!receiptAbsent && show) || "all";
  const merged = useMemo(
    () =>
      mergeSteps(
        kind === "memory" ? NO_STEPS : steps,
        kind === "code" ? NO_READS : reads,
        kind !== "memory" && !!shown?.next,
        stays,
      ),
    [kind, steps, reads, shown?.next, stays],
  );
  const rows = useMemo(() => firstReads(merged, readsDrawn, readerAt), [merged, readsDrawn, readerAt]);
  // Whether the list goes on: with rows that are here and not drawn, or with a page of code steps.
  const undrawn = rows.length < merged.length;
  const goesOn = undrawn || (more && kind !== "memory");
  const shared = useMemo(() => sharedSeconds(steps, reads), [steps, reads]);

  // The list shows once both reads have answered or failed, or with one of them after a
  // second. A session with memory steps and no code step opens on Memory: said once, when
  // both are known, and never to a person who is in the list already.
  const codeSettled = shown !== null || error !== null;
  const receiptSettled = receipt !== null || receiptError !== null;
  const settled = codeSettled && receiptSettled;
  const section = useRef<HTMLElement | null>(null);
  const decided = useRef(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setWaiting(false), LATE_MS);
    return () => window.clearTimeout(timer);
  }, []);
  useLayoutEffect(() => {
    if (!settled) return;
    setWaiting(false);
    if (decided.current) return;
    decided.current = true;
    const inList = opened.size > 0 || !!section.current?.contains(document.activeElement);
    const noCode = codeOff || shown?.data.total_steps === 0;
    if (show === null && !inList && noCode && reads.length > 0) setShowState("memory");
  }, [settled]);

  const markShown = useLastPageFocus({
    // The memory steps wait for no page of code steps.
    loading: loadingMore && kind !== "memory",
    more: goesOn,
    rows: () =>
      [...(stepsList.current?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [
        el.dataset.step ?? "",
        el,
      ]),
    fallback: () => null,
  });

  const drawMore = () => setReadsDrawn((n) => n + READS_DRAWN);
  // Load more extends the steps of the read on screen only; the lane and the compare block
  // came with page 1.
  const loadMore = async () => {
    if (!current || !shown?.next) return;
    const at = shown.key;
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await codeSessionTimeline({
        org,
        session_id: session,
        compare_with: compare ?? "",
        since_hours: hours,
        cursor: shown.next,
      });
      if (keyRef.current !== at) return;
      setShown((s) => (s && s.key === at ? { ...s, steps: [...s.steps, ...page.steps], next: page.next_cursor } : s));
      // The page adds no row to Memory, where the reader may have gone meanwhile.
      if (listed.current?.kind !== "memory") drawMore();
    } catch (e) {
      if (keyRef.current === at) setMoreError(e);
    } finally {
      if (keyRef.current === at) setLoadingMore(false);
    }
  };

  // The step each event id and trace id names, for a follow-up's link to its answer.
  const answerAt = useMemo(() => {
    const at = new Map<string, number>();
    steps.forEach((s, i) => {
      for (const id of [s.event_id, s.trace_run_id]) if (id && !at.has(id)) at.set(id, i);
    });
    return at;
  }, [steps]);
  const answerAtRef = useRef(answerAt);
  answerAtRef.current = answerAt;
  const follow = useCallback(
    (follows: string) => {
      const i = answerAtRef.current.get(follows);
      if (i === undefined) return;
      openStep(codeKey(i));
      stepsList.current?.querySelector<HTMLElement>(`[data-step="${codeKey(i)}"]`)?.focus();
    },
    [openStep],
  );
  const branches = useMemo(() => new Map((repos ?? []).map((r) => [r.namespace, r.branch])), [repos]);
  // A lane call can be on a repository no step is on, and its row then names it as the steps' do.
  const manyRepos = useMemo(
    () => new Set([...steps, ...(shown?.data.unattributed ?? [])].map((s) => s.namespace)).size > 1,
    [steps, shown],
  );

  const back = readBackLabel();
  const backLink = (
    <div className="mb-2">
      <Link
        component="button"
        type="button"
        size="sm"
        onClick={() => (back ? history.back() : navigate("code", { query: {} }))}
      >
        <Icon name="arrow-left" size="sm" aria-hidden="true" />
        Back to {back ?? PAGE}
      </Link>
    </div>
  );
  const data = shown?.data ?? null;
  const client = data?.client || receipt?.client || "";
  // Only the code half says whose session it is: the receipt's `own` is of any call the caller
  // made in it, such as opening one of its memories.
  const own = !!data?.own;
  const header = (
    <PageHeader
      title="Session timeline"
      description="What Loom served and what the code hook checked in this session, in order."
      actions={
        data && (
          <>
            {compare && (
              <>
                <Chip
                  label={`Compared with ${short(compare)}`}
                  selected
                  onRemove={() => setCompare(null)}
                  removeLabel="Stop comparing"
                />
                <Link
                  component="button"
                  type="button"
                  size="sm"
                  onClick={() =>
                    navigate("code", {
                      query: { session: compare, hours: String(hours) },
                      back: `session ${short(session)}`,
                    })
                  }
                >
                  {`Open ${short(compare)}`}
                </Link>
              </>
            )}
            {/* Only code steps are compared. */}
            {data.total_steps > 0 && (
              <Button type="secondary" htmlType="button" onClick={() => setPicking(true)}>
                Compare with…
              </Button>
            )}
          </>
        )
      }
    >
      <span className="font-mono text-xs">{session.slice(0, 16)}</span>
      <CopyButton text={session} label="Copy session id" className="shrink-0" />
      {client && <Badge text={sessionClient(client)} state="neutral" size="sm" />}
      <ScopeBadge kind="org" value={org} />
    </PageHeader>
  );

  if (codeAbsent && receiptAbsent)
    return (
      <PageContainer>
        {backLink}
        {header}
        <p className="text-sm text-text-muted">This server does not show session timelines yet.</p>
      </PageContainer>
    );

  const rereadCode = () => setCodeReads((n) => n + 1);
  const rereadReceipt = () => setReceiptReads((n) => n + 1);
  const failed = shown === null && receipt === null && settled;
  const nothing =
    steps.length + reads.length === 0 && (data || codeAbsent) && (receiptAbsent || !!receipt?.empty_reason);
  const ready = settled || (!waiting && (codeSettled || receiptSettled));
  listed.current = ready ? { rows, opened, kind } : null;

  // A half that is not read, or that the caller sees nothing of, has no number, and All none
  // without both.
  const codeCount = data && !codeOff ? data.total_steps : null;
  const memoryCount = receipt?.totals?.reads ?? null;
  const allCount = codeCount !== null && memoryCount !== null ? codeCount + memoryCount : null;
  const caveats = receipt?.coverage ? coverageLines(receipt.coverage) : [];
  // The steps of the view, for the count under it.
  const inView = (kind === "memory" ? 0 : (codeCount ?? 0)) + (kind === "code" ? 0 : (memoryCount ?? 0));
  const cut = !!receipt?.coverage?.truncated;
  // What was not recorded, not kept or not read may have been served.
  const noMemory =
    receipt && (receipt.empty_reason || memoryCount === 0) && !cut && caveats.length === 0
      ? noMemoryLine(receipt, client, own, isAuthDisabled())
      : null;
  const served = receipt?.totals?.memories ?? 0;
  const silent = receipt && silentLine(receipt);
  // What the last read answered, that the reader sees nothing of the session included. A half it
  // came without says so in its own place.
  const held = halves(receipt?.reads || receipt?.empty_reason, receipt?.cost || receipt?.empty_reason);
  const unrefreshed =
    receiptError === null ? stale && `${stale}.` : held && `${held}: ${errorLine(receiptError, { read: true })}`;

  const lane = data?.unattributed ?? [];
  const comparing = current && !!data?.compare;
  const who = own ? "Your account" : data?.actor || "This person";
  // Each step's time, and each lane call's, counts from the session's start.
  const start = outer(data?.first_ts ?? null, receipt?.first_ts ?? null, false) ?? "";
  const end = outer(data?.last_ts ?? null, receipt?.last_ts ?? null, true);
  return (
    <PageContainer>
      {backLink}
      {header}
      <p role="status" className="sr-only">
        {landed}
      </p>
      <div className="mb-3 space-y-2 empty:hidden">
        {/* The page has no Refresh, and picking the failed read's compare or window again
            changes nothing: Try again reads it again. */}
        {shown && error !== null && (
          <ReadFailed
            text={`Showing the last read; couldn't refresh the session: ${errorLine(error, { read: true })}`}
            onRetry={rereadCode}
          />
        )}
        {receipt && unrefreshed && (
          <ReadFailed text={`Showing the last read; couldn't refresh ${unrefreshed}`} onRetry={rereadReceipt} />
        )}
        {!receiptAbsent && !failed && (
          <SessionCost receipt={receipt} client={client} reading={reading} onRetry={rereadReceipt} />
        )}
      </div>
      {!ready ? (
        <LoadingSkeleton label="Loading the session">
          <div className="space-y-2">
            {[0, 1, 2, 3].map((i) => (
              <RowSkeleton key={i} />
            ))}
          </div>
        </LoadingSkeleton>
      ) : failed ? (
        <ListState
          kind="error"
          things="the session"
          error={codeAbsent ? receiptError : error}
          onRetry={() => {
            rereadCode();
            if (!receiptAbsent) rereadReceipt();
          }}
        />
      ) : (
        <div className="space-y-5" aria-busy={(shown && loading) || undefined}>
          {nothing ? (
            <EmptyTimeline
              reason={codeOff ? "trace_log_off" : (data?.empty_reason ?? "")}
              noMemory={noMemory}
              hours={hours}
              onLookBack={() => setHours(TIMELINE_MAX_HOURS)}
            />
          ) : (
            <>
              <div className="space-y-1 text-xs text-text-muted">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="tabular">
                    {[
                      allCount !== null || receiptAbsent
                        ? counted(allCount ?? codeCount ?? 0, "step")
                        : codeCount !== null
                          ? counted(codeCount, "code step")
                          : memoryCount !== null && counted(memoryCount, "memory step"),
                      served > 0 && memoriesServed(served),
                      start && end && `${listTime(start)} to ${listTime(end)}`,
                      own && "your session",
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                  {!own && data?.actor && (
                    <>
                      <NameBadge name={data.actor} />
                      <span>You see this session as a maintainer of the repositories it touched.</span>
                    </>
                  )}
                </div>
                {silent && <p className="tabular">{silent}</p>}
              </div>
              {data && current && compare && <Compared compare={compare} block={data.compare} hours={hours} />}
              {data?.truncated && <FirstOnly what="steps" />}
              {cut && (served >= READ_MAX ? <FirstOnly what="memories" /> : <Alert state="info" text={TRUNCATED} />)}
              <section ref={section}>
                <SectionHeading level={2} label="Steps" />
                {!receiptAbsent && (
                  <div className="mb-2">
                    <ButtonGroup
                      aria-label="Steps shown"
                      selected={kind}
                      onClick={(value) => setShow(value as Kind)}
                      options={[
                        { value: "all", label: withCount("All", allCount) },
                        { value: "code", label: withCount("Code", codeCount) },
                        { value: "memory", label: withCount("Memory", memoryCount) },
                      ]}
                    />
                  </div>
                )}
                <div className="space-y-1 pb-2 text-xs text-text-muted empty:hidden">
                  {codeOff ? (
                    <p>Code steps are not recorded on this server.</p>
                  ) : (
                    !shown && (
                      <Missing things="the code steps" loading={error === null} error={error} onRetry={rereadCode} />
                    )
                  )}
                  {!receiptAbsent && !receipt?.empty_reason && !receipt?.reads && (
                    <Missing things="the memory steps" loading={reading} error={receiptError} onRetry={rereadReceipt} />
                  )}
                  {caveats.map((line) => (
                    <p key={line}>{line}</p>
                  ))}
                  {receipt?.coverage && !namesSession(client) && <p>{SESSIONLESS}</p>}
                </div>
                {rows.length === 0 && kind !== "memory" && codeCount === 0 && (
                  <EmptyTimeline
                    reason={data?.empty_reason ?? ""}
                    hours={hours}
                    onLookBack={() => setHours(TIMELINE_MAX_HOURS)}
                  />
                )}
                {rows.length === 0 && noMemory && (kind === "memory" || (kind === "all" && codeCount === null)) && (
                  <p className="text-sm text-text-muted">{noMemory}</p>
                )}
                <div
                  id="session-steps"
                  ref={(el) => {
                    stepsList.current = el;
                    stepsNav(el);
                  }}
                  className="space-y-2"
                >
                  {rows.map((row) => {
                    const name = rowKey(row);
                    const step = { rowKey: name, start, open: opened.has(name), onToggle: toggleStep };
                    return row.kind === "memory" ? (
                      <MemoryStepRow
                        key={name}
                        {...step}
                        read={row.read}
                        sameSecond={shared.has(secondOf(row.read.ts))}
                      />
                    ) : (
                      <TimelineStepRow
                        key={name}
                        {...step}
                        step={row.step}
                        branch={branches.get(row.step.namespace) ?? null}
                        manyRepos={manyRepos}
                        followAt={stepFollowAt(row.step, answerAt, steps, start)}
                        onFollow={follow}
                        comparing={comparing}
                        sameSecond={shared.has(secondOf(row.step.ts))}
                      />
                    );
                  })}
                </div>
                {/* Outside the rows' one tab stop: the button is a stop of its own. */}
                {goesOn && (
                  <div className="mt-3 flex flex-wrap items-center gap-3">
                    <BusyButton
                      type="secondary"
                      htmlType="button"
                      busy={loadingMore && !undrawn}
                      onClick={() => {
                        markShown(rows.map(rowKey));
                        if (undrawn) drawMore();
                        else void loadMore();
                      }}
                    >
                      {undrawn ? "Show more" : "Load more"}
                    </BusyButton>
                    <span className="text-xs text-text-muted tabular">
                      {`${fmtInt(rows.length)} of ${fmtInt(inView)} steps`}
                    </span>
                  </div>
                )}
                {kind !== "memory" && moreError !== null && (
                  <p role="status" className="mt-2 text-xs text-text-muted">
                    {`Couldn't load more steps: ${errorLine(moreError, { read: true })}`}
                  </p>
                )}
              </section>
              {lane.length > 0 && (
                <section>
                  <SectionHeading
                    level={2}
                    label="Session unknown"
                    count={lane.length}
                    hint={`${who} made these code tool calls in this session's time window; they carried no session id, from a client whose connection does not say which session it belongs to. They may belong to this session or to another one running at the same time.`}
                    fold={{ open: laneOpen, onToggle: () => setLaneOpen(!laneOpen), controls: "session-unknown" }}
                  />
                  <div id="session-unknown" ref={laneNav} hidden={!laneOpen} className="space-y-2">
                    {laneOpen &&
                      lane.map((s, i) => (
                        <TimelineStepRow
                          key={i}
                          step={s}
                          rowKey={codeKey(i)}
                          start={start}
                          branch={branches.get(s.namespace) ?? null}
                          manyRepos={manyRepos}
                          open={laneOpened.has(codeKey(i))}
                          onToggle={toggleLaneStep}
                          followAt={null}
                          onFollow={follow}
                          comparing={false}
                          sameSecond={false}
                        />
                      ))}
                  </div>
                </section>
              )}
            </>
          )}
        </div>
      )}
      {picking && (
        <CompareDialog
          org={org}
          session={session}
          namespace={steps[0]?.namespace ?? ""}
          repos={repos}
          onClose={() => setPicking(false)}
          onPick={(id, firstTs) => {
            setPicking(false);
            setCompare(id);
            if (firstTs) {
              const h = Math.min(TIMELINE_MAX_HOURS, hoursSince(firstTs));
              if (h > hours) setHours(h);
            }
          }}
        />
      )}
    </PageContainer>
  );
}

const withCount = (label: string, n: number | null): string => (n === null ? label : `${label} ${fmtInt(n)}`);

/** Steps that are being read (`loading`), or could not be: `error` is null when the answer came
 *  without them. */
function Missing({
  things,
  loading,
  error,
  onRetry,
}: {
  things: string;
  loading: boolean;
  error: unknown;
  onRetry: () => void;
}) {
  if (loading) return <Loading label={`Loading ${things}`} layout="inline" />;
  const why = error === null ? "." : `: ${errorLine(error, { read: true })}`;
  return <ReadFailed text={`Couldn't load ${things}${why}`} onRetry={onRetry} />;
}

/** A session cut at the most steps or memories that are read of one. */
function FirstOnly({ what }: { what: string }) {
  return (
    <Alert
      state="info"
      text={
        <>
          <strong className="font-medium">{`More than ${fmtInt(READ_MAX)} ${what}.`}</strong>
          {` The timeline shows the first ${fmtInt(READ_MAX)} of this session.`}
        </>
      }
    />
  );
}

/** For a step that follows an answer, when that answer was, if it is loaded; else null. */
function stepFollowAt(
  step: TimelineStep,
  answerAt: ReadonlyMap<string, number>,
  steps: readonly TimelineStep[],
  start: string,
): string | null {
  const i = step.follows ? answerAt.get(step.follows) : undefined;
  return i === undefined ? null : elapsedText(start, steps[i].ts);
}

function EmptyTimeline({
  reason,
  noMemory,
  hours,
  onLookBack,
}: {
  reason: string;
  /** Why no memory step is listed. */
  noMemory?: string | null;
  hours: number;
  onLookBack: () => void;
}) {
  const lookBack = hours < TIMELINE_MAX_HOURS ? { label: "Look back 180 days", onClick: onLookBack } : undefined;
  const andMemory = (description: string) => (noMemory ? `${description} ${noMemory}` : description);
  if (reason === "trace_log_off") {
    const [title, description] = EMPTY_WORDS.trace_log_off;
    return (
      <EmptyState
        icon="history"
        title={title}
        description={andMemory(description)}
        // Only a memory step can be further back.
        action={noMemory ? lookBack : undefined}
      />
    );
  }
  return (
    <EmptyState
      icon="history"
      title="No code lookups to show"
      description={andMemory(
        `Nothing is recorded for this session in the repositories you can read in the last ${windowWords(hours)}. You see your own sessions; a repository's maintainers see everyone's.`,
      )}
      action={lookBack}
    />
  );
}

/** What only one of the two sessions touched: the files and the symbols, each side. */
function Compared({ compare, block, hours }: { compare: string; block: CompareBlock | null; hours: number }) {
  if (!block)
    return (
      <p className="text-sm text-text-muted">
        {`No step of ${short(compare)} is recorded in the repositories you can read in the last ${windowWords(hours)}, so nothing is compared.`}
      </p>
    );
  return (
    <section className="grid gap-4 md:grid-cols-2">
      <CompareSide title="Only in this session" side={block.only_here} none="Nothing only here." />
      <CompareSide title={`Only in ${short(compare)}`} side={block.only_there} none="Nothing only there." />
    </section>
  );
}

function CompareSide({ title, side, none }: { title: string; side: CompareBlock["only_here"]; none: string }) {
  return (
    <div>
      <SectionHeading level={2} label={title} />
      {side.paths.length === 0 && side.symbols.length === 0 ? (
        <p className="text-sm text-text-muted">{none}</p>
      ) : (
        <div className="space-y-2">
          <TouchedNames label="Files" names={side.paths} />
          <TouchedNames label="Symbols" names={side.symbols} />
        </div>
      )}
    </div>
  );
}

function TouchedNames({ label, names }: { label: string; names: readonly string[] }) {
  const [all, setAll] = useState(false);
  if (names.length === 0) return null;
  return (
    <div>
      <div className="text-xs font-medium text-text-muted">{`${label} (${fmtInt(names.length)})`}</div>
      <ul className="font-mono text-xs">
        {(all ? names : names.slice(0, NAMES_SHOWN)).map((n) => (
          <li key={n} className="break-all">
            {n}
          </li>
        ))}
      </ul>
      {names.length > NAMES_SHOWN && (
        <Button type="empty" htmlType="button" onClick={() => setAll((v) => !v)}>
          {all ? "Show fewer" : `Show all ${fmtInt(names.length)}`}
        </Button>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Compare with another session
// ---------------------------------------------------------------------------

type Scope = "this" | "all";

/** The sessions read for one scope, appended in order. */
interface Listed {
  scope: Scope;
  rows: AgentSessionRow[];
  next: string;
}

function CompareDialog({
  org,
  session,
  namespace,
  repos,
  onClose,
  onPick,
}: {
  org: string;
  session: string;
  /** The session's first step's namespace: "This repository" lists every branch of it. "" when
   *  the session has no step. */
  namespace: string;
  repos: readonly CodeRepoSummary[] | null;
  onClose: () => void;
  onPick: (id: string, firstTs?: string) => void;
}) {
  const [scope, setScope] = useState<Scope>(namespace ? "this" : "all");
  const [listed, setListed] = useState<Listed | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [filter, setFilter] = useState("");
  const [pasted, setPasted] = useState("");
  const [pasteProblem, setPasteProblem] = useState<string | null>(null);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const rowNav = useRowNav();
  const ns = scope === "this" ? namespace : "";

  useAbortableEffect(
    (signal, live) => {
      setListed(null);
      setError(null);
      setLoadingMore(false);
      return codeAgentSessions({ org, namespace: ns, since_days: COMPARE_DAYS }, { signal }).then(
        (a) => {
          if (live()) setListed({ scope, rows: a.sessions, next: a.next_cursor });
        },
        (e: unknown) => {
          if (live()) setError(e);
        },
      );
    },
    [org, ns, scope],
  );

  const loadMore = async () => {
    if (!listed?.next) return;
    const at = listed.scope;
    setLoadingMore(true);
    setError(null);
    try {
      const page = await codeAgentSessions({ org, namespace: ns, since_days: COMPARE_DAYS, cursor: listed.next });
      if (scopeRef.current !== at) return;
      setListed((l) =>
        l && l.scope === at ? { ...l, rows: [...l.rows, ...page.sessions], next: page.next_cursor } : l,
      );
    } catch (e) {
      if (scopeRef.current === at) setError(e);
    } finally {
      if (scopeRef.current === at) setLoadingMore(false);
    }
  };

  const repoOf = useMemo(() => new Map((repos ?? []).map((r) => [r.namespace, r])), [repos]);
  // One repository's sessions name the branch; every repository's name the repository too.
  const label = (n: string) => {
    const r = repoOf.get(n);
    if (!r) return n;
    return scope === "this" ? r.branch : `${r.repo} @ ${r.branch}`;
  };
  const words = (s: AgentSessionRow) => {
    const first = s.namespaces[0] ? label(s.namespaces[0]) : "";
    const others = s.namespaces.length > 1 ? ` +${s.namespaces.length - 1}` : "";
    return [
      s.own ? "you" : s.actor,
      clientLabel(s.client),
      `${first}${others}`,
      listTime(s.last_ts),
      `${fmtInt(s.checked)} checked`,
    ]
      .filter(Boolean)
      .join(" · ");
  };
  const needle = filter.trim().toLowerCase();
  // A session that used only memory touched no path or symbol to compare.
  const others = (listed?.rows ?? []).filter((s) => s.session_id !== session && usedCode(s));
  const matching = needle
    ? others.filter((s) =>
        [s.own ? "you" : s.actor, ...s.namespaces.map(label)].some((t) => t.toLowerCase().includes(needle)),
      )
    : others;

  const comparePasted = () => {
    const id = pasted.trim();
    if (!id) setPasteProblem("Paste a session id, or pick a session above.");
    else if (!isSessionId(id))
      setPasteProblem("A session id is 1 to 128 letters, digits, underscores, dots, colons or hyphens.");
    else if (id === session) setPasteProblem("That is this session's id; paste another session's.");
    else onPick(id);
  };

  return (
    <Modal
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title="Compare with another session"
      description="Pick a session to mark what only one of the two touched, or paste a session id."
      className="max-w-[560px] w-full"
    >
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          comparePasted();
        }}
      >
        <div className="flex flex-wrap items-end gap-2">
          <Select
            label="Repositories"
            value={scope}
            onSelect={(v) => setScope(v === "this" ? "this" : "all")}
            className="w-48"
          >
            {namespace && <Select.Item value="this">This repository</Select.Item>}
            <Select.Item value="all">All you can read</Select.Item>
          </Select>
          <div className="min-w-40 flex-1">
            <SearchField
              value={filter}
              onChange={setFilter}
              placeholder="Filter by person or branch"
              aria-label="Filter by person or branch"
              // Enter would submit the form, comparing the pasted id.
              onKeyDown={(e) => {
                if (e.key === "Enter") e.preventDefault();
              }}
            />
          </div>
        </div>
        {error !== null && !listed ? (
          <p role="status" className="text-sm text-text-muted">
            {`Paste a session id instead; couldn't load sessions: ${errorLine(error, { read: true })}`}
          </p>
        ) : !listed ? (
          <LoadingSkeleton label="Loading sessions">
            <div className="space-y-2">
              <RowSkeleton />
              <RowSkeleton />
            </div>
          </LoadingSkeleton>
        ) : (
          <div className="space-y-2">
            {matching.length === 0 ? (
              <p className="text-sm text-text-muted">
                {others.length === 0 && !listed.next
                  ? `No other session in the last ${COMPARE_DAYS} days; paste a session id.`
                  : "No loaded session matches; load more or paste a session id."}
              </p>
            ) : (
              <div ref={rowNav} className="max-h-72 space-y-1 overflow-y-auto">
                {matching.map((s) => (
                  <ListRow key={s.session_id}>
                    <button
                      type="button"
                      data-row-open=""
                      title={s.session_id}
                      onClick={() => onPick(s.session_id, s.first_ts)}
                      className="list-row-open block w-full text-left text-sm"
                    >
                      {words(s)}
                    </button>
                  </ListRow>
                ))}
              </div>
            )}
            {listed.next && (
              <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={() => void loadMore()}>
                Load more
              </BusyButton>
            )}
            {error !== null && (
              <p role="status" className="text-xs text-text-muted">
                {`Couldn't load more sessions: ${errorLine(error, { read: true })}`}
              </p>
            )}
          </div>
        )}
        <TextField
          id="compare-session-id"
          label="Session id"
          value={pasted}
          onChange={(v) => {
            setPasted(v);
            setPasteProblem(null);
          }}
          {...fieldError("compare-session-id-error", pasteProblem)}
        />
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit">
            Compare
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
