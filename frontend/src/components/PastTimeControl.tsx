import { useEffect, useId, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Popover } from "@clickhouse/click-ui/Popover";
import { TextField } from "@clickhouse/click-ui/TextField";
import { getMemory, type Coverage, type CoverageGap, type Identity, type MemoryDetail } from "../api";
import { errorLine } from "../lib/errorWords";
import { formatValue } from "../lib/format";
import { setViewParam, useStore } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";
import { Alert } from "./ui";
import { PopoverTrigger } from "./ui/Menu";

/** The two times a read of the past is asked at; null where none is chosen. */
export interface PastTime {
  /** Record time: what a read at that instant would have returned. */
  knownAsOf: string | null;
  /** World time: what held on that date. */
  asOf: string | null;
}

const KNOWN_AS_OF = "known_as_of";
const AS_OF = "as_of";

/** The chosen times, kept in the address as `?known_as_of=` and `?as_of=`, so a reload, a
 *  copied link and Back show the same read. The setter rewrites the current entry, and
 *  every reader of the two times is drawn again: a time chosen under a memory's History
 *  is the time of the Memories list behind it. */
export function usePastTime(): [PastTime, (next: PastTime) => void] {
  const knownAsOf = useUrlParam(KNOWN_AS_OF);
  const asOf = useUrlParam(AS_OF);
  useStore((s) => s.pastTimeSeq);
  const set = (next: PastTime) => {
    setViewParam(KNOWN_AS_OF, next.knownAsOf);
    setViewParam(AS_OF, next.asOf);
    // The address moved without a navigation: each reader reads it again.
    useStore.setState((s) => ({ pastTimeSeq: s.pastTimeSeq + 1 }));
  };
  return [{ knownAsOf: knownAsOf || null, asOf: asOf || null }, set];
}

export function timeChosen(time: PastTime): boolean {
  return time.knownAsOf !== null || time.asOf !== null;
}

const GAP_WORDS: Record<string, string> = {
  before_retained_history: "The time asked is before the history this namespace keeps.",
  retention_window: "Keys past the retention window may have left.",
  pending: "Writes near the time asked may not have settled yet.",
  cut: "A key has more versions than one read counts.",
  date_not_stated: "The answer rests on a date the writer did not state.",
};

function gapLine(gap: CoverageGap): string {
  const words = GAP_WORDS[gap.reason] ?? gap.reason;
  return gap.count == null ? words : `${words} (${gap.count})`;
}

/**
 * The two inputs of a read of the past, "As recorded at" and "About the date", and what
 * the answer shown covers: the coverage sentence, a "complete" or "incomplete" mark, and
 * the gaps in a popover.
 */
export function PastTimeControl({
  time,
  onChange,
  coverage,
}: {
  time: PastTime;
  onChange: (next: PastTime) => void;
  /** The coverage block of the answer shown; null while none is. */
  coverage?: Coverage | null;
}) {
  const id = useId();
  const [knownAsOf, setKnownAsOf] = useState(time.knownAsOf ?? "");
  const [asOf, setAsOf] = useState(time.asOf ?? "");
  // The address moved under the form (Back, a link): show its times.
  useEffect(() => {
    setKnownAsOf(time.knownAsOf ?? "");
    setAsOf(time.asOf ?? "");
  }, [time.knownAsOf, time.asOf]);
  const gaps = coverage?.gaps ?? [];
  return (
    <div className="space-y-2">
      <form
        className="grid gap-2 sm:grid-cols-[1fr_1fr_auto] items-end"
        onSubmit={(event) => {
          event.preventDefault();
          onChange({ knownAsOf: knownAsOf.trim() || null, asOf: asOf.trim() || null });
        }}
      >
        <TextField
          id={`${id}-known`}
          label="As recorded at"
          placeholder="2030-01-31T09:00:00Z"
          value={knownAsOf}
          onChange={setKnownAsOf}
        />
        <TextField id={`${id}-about`} label="About the date" placeholder="2030-01-31" value={asOf} onChange={setAsOf} />
        <div className="flex gap-2">
          <Button type="secondary" htmlType="submit">
            Show
          </Button>
          {timeChosen(time) && (
            <Button type="empty" htmlType="button" onClick={() => onChange({ knownAsOf: null, asOf: null })}>
              Today
            </Button>
          )}
        </div>
      </form>
      {coverage && (
        <div className="flex flex-wrap items-center gap-2 text-sm" data-testid="past-time-coverage">
          <Badge
            size="sm"
            state={coverage.complete ? "success" : "warning"}
            text={coverage.complete ? "complete" : "incomplete"}
          />
          <span className="text-text-muted">{coverage.summary}</span>
          {gaps.length > 0 && (
            <Popover>
              <PopoverTrigger>
                <Button type="empty" htmlType="button">
                  {gaps.length === 1 ? "1 gap" : `${gaps.length} gaps`}
                </Button>
              </PopoverTrigger>
              <Popover.Content align="start" aria-label="What the answer may leave out" className="max-w-[360px]">
                <ul className="space-y-1 text-sm">
                  {gaps.map((gap) => (
                    <li key={`${gap.kind}:${gap.reason}`}>{gapLine(gap)}</li>
                  ))}
                </ul>
              </Popover.Content>
            </Popover>
          )}
        </div>
      )}
    </div>
  );
}

/** What a read of one key at the chosen times answered. */
export type PastRead =
  | { state: "idle" }
  | { state: "loading" }
  | { state: "answered"; answer: MemoryDetail; coverage: Coverage }
  | { state: "failed"; message: string };

/** The answer without `coverage` is today's row from a server that did not read the time
 *  fields: it is an error, never shown as the value of then. */
const NOT_ANSWERED =
  "The server did not answer for the time asked: its answer carries no coverage. Nothing is shown; try again.";

/** Reads `memoryKey` at `time` while `enabled` and a time is chosen. */
export function usePastRead(identity: Identity, memoryKey: string | null, time: PastTime, enabled: boolean): PastRead {
  const [read, setRead] = useState<PastRead>({ state: "idle" });
  // The parts, not the object: a parent rebuilds the identity on each render.
  const { org, namespace, agent, user_id, session_id } = identity;
  const { knownAsOf, asOf } = time;
  useEffect(() => {
    if (!enabled || !memoryKey || (knownAsOf === null && asOf === null)) {
      setRead({ state: "idle" });
      return;
    }
    const abort = new AbortController();
    setRead({ state: "loading" });
    // The whole identity, as the live read sends it: a row filed under a user or a
    // session is read under them.
    getMemory({ org, namespace, agent, user_id, session_id }, memoryKey, {
      known_as_of: knownAsOf ?? undefined,
      as_of: asOf ?? undefined,
      signal: abort.signal,
    })
      .then((answer) => {
        if (abort.signal.aborted) return;
        setRead(
          answer.coverage
            ? { state: "answered", answer, coverage: answer.coverage }
            : { state: "failed", message: NOT_ANSWERED },
        );
      })
      .catch((err: unknown) => {
        if (!abort.signal.aborted) setRead({ state: "failed", message: errorLine(err, { read: true }) });
      });
    return () => abort.abort();
  }, [enabled, memoryKey, org, namespace, agent, user_id, session_id, knownAsOf, asOf]);
  return read;
}

const SINCE: Record<string, { text: string; state: BadgeState }> = {
  current: { text: "unchanged since", state: "success" },
  changed: { text: "changed since", state: "warning" },
  deleted: { text: "deleted since", state: "danger" },
};

/** What a read at a time or of a version says when it serves no text, by its verdict. */
export const VERDICT_WORDS: Record<string, string> = {
  no_recorded_assertion: "Nothing was recorded under this key at that time.",
  not_retained: "This key is past its retention window, so what it held is not kept.",
  withdrawn: "What was recorded then was withdrawn.",
  ended: "What was recorded had ended by that date.",
  pending: "The time asked is too recent to be settled. Ask again shortly.",
  redacted: "This version was redacted. Its text is not kept.",
};

/** The value as recorded at the chosen times, with its `since` as a badge; the verdict
 *  in words when nothing is served. */
export function PastTimeAnswer({ read }: { read: PastRead }) {
  if (read.state === "idle") return null;
  if (read.state === "loading") {
    return (
      <p role="status" className="text-sm text-text-muted">
        Reading what was recorded then
      </p>
    );
  }
  if (read.state === "failed") return <Alert role="alert" state="danger" size="small" text={read.message} />;
  const { answer } = read;
  const verdict = answer.verdict ?? "";
  const since = answer.since ? SINCE[answer.since] : undefined;
  if (answer.withheld) {
    return <p className="text-sm text-text-muted">The text matches a deletion and is not shown.</p>;
  }
  if (verdict !== "value" || !answer.found) {
    return (
      <p className="text-sm text-text-muted" data-testid="past-time-verdict">
        {VERDICT_WORDS[verdict] ?? `Nothing is served for that time (${verdict}).`}
      </p>
    );
  }
  return (
    <div className="space-y-1" data-testid="past-time-value">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        {since && <Badge size="sm" state={since.state} text={since.text} />}
        {answer.recorded_at && <span>recorded {answer.recorded_at}</span>}
        {answer.actor && <span>by {answer.actor}</span>}
      </div>
      <pre className="whitespace-pre-wrap break-words text-sm">{formatValue(answer.value)}</pre>
    </div>
  );
}
