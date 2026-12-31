/**
 * MemoryStepRow — one memory step of a session's timeline: the memories one answer served.
 * The head says when, what began it and which keys; the line under it counts the memories
 * and names only what tells the reader something. The open row lists each memory with what
 * it is now, what happened to it since and what the session reported of it; its key opens
 * the memory's drawer. Memoised, as the code steps beside it.
 */
import { memo } from "react";
import type { BadgeState } from "@clickhouse/click-ui/Badge";
import type { MemoryRead, ServedMemory } from "../../api/session";
import { ListRow, MetaList, MetaRow } from "../../components/ui";
import { KeyButton } from "../../components/ui/KeyButton";
import { withCode } from "../../components/ui/withCode";
import { fmtInt, listTimeTitle } from "../../lib/format";
import { LIKELY_USED } from "../../lib/runsWords";
import { SAME_SECOND, triggerText } from "../../lib/sessionWords";
import { useStore } from "../../lib/state";
import { StepBadge, StepHead, type TimelineStepRowProps } from "./TimelineStepRow";

interface Fact {
  text: string;
  tip: string;
  state: BadgeState;
  /** Counted on the closed row. */
  counted: boolean;
  holds: (m: ServedMemory) => boolean;
}

const REPORTED: readonly Fact[] = [
  {
    text: "used",
    tip: "The agent reported that it used the memory.",
    state: "success",
    counted: true,
    holds: (m) => m.used,
  },
  {
    text: "likely used",
    tip: LIKELY_USED,
    state: "neutral",
    counted: false,
    holds: (m) => m.likely_used,
  },
  {
    text: "misled",
    tip: "The agent reported that the memory sent it the wrong way.",
    state: "warning",
    counted: true,
    holds: (m) => m.misled,
  },
];
const SINCE: readonly Fact[] = [
  {
    text: "changed since",
    tip: "The memory's text or standing has changed since it was served.",
    state: "neutral",
    counted: true,
    holds: (m) => m.since === "changed",
  },
  {
    text: "deleted since",
    tip: "The memory was deleted or expired after it was served.",
    state: "neutral",
    counted: true,
    holds: (m) => m.since === "deleted",
  },
];
const NOW: readonly Fact[] = [
  { text: "pinned", tip: "It is pinned now.", state: "neutral", counted: false, holds: (m) => m.pinned },
  { text: "verified", tip: "Its text is verified now.", state: "neutral", counted: false, holds: (m) => m.verified },
];
const FACTS = [...NOW, ...SINCE, ...REPORTED];
/** The closed row leads with what the session reported. */
const COUNTED = [...REPORTED, ...SINCE].filter((f) => f.counted);

export interface MemoryStepRowProps extends Pick<TimelineStepRowProps, "rowKey" | "start" | "open" | "onToggle"> {
  read: MemoryRead;
  /** A code step happened in the same second. */
  sameSecond: boolean;
}

export const MemoryStepRow = memo(function MemoryStepRow({
  read,
  rowKey,
  start,
  open,
  onToggle,
  sameSecond,
}: MemoryStepRowProps) {
  const { items } = read;
  return (
    <ListRow active={open}>
      <StepHead rowKey={rowKey} ts={read.ts} start={start} icon="clock" open={open} onToggle={onToggle}>
        <span className="text-sm font-semibold break-words sm:max-w-3/4 sm:shrink-0 sm:truncate">
          {withCode(triggerText(read))}
        </span>
        <span className="min-w-0 truncate font-mono text-xs">{items.map((m) => m.memory_key).join(", ")}</span>
      </StepHead>
      <div className="list-row-control mt-1 flex flex-wrap items-center gap-1.5 text-xs text-text-muted">
        <span className="tabular">{`${fmtInt(items.length)} ${items.length === 1 ? "memory" : "memories"}`}</span>
        {COUNTED.map(({ text, tip, state, holds }) => {
          const n = items.filter(holds).length;
          return n > 0 && <StepBadge key={text} text={`${fmtInt(n)} ${text}`} tip={tip} state={state} />;
        })}
      </div>
      {open && <Served read={read} sameSecond={sameSecond} />}
    </ListRow>
  );
});

function Served({ read, sameSecond }: Pick<MemoryStepRowProps, "read" | "sameSecond">) {
  const inspect = useStore((s) => s.inspect);
  const { items } = read;
  const manyNamespaces = new Set(items.map((m) => m.namespace)).size > 1;
  const silent = items.filter((m) => !REPORTED.some((f) => f.holds(m))).length;
  return (
    <div className="list-row-control mt-2 space-y-2">
      <MetaList>
        <MetaRow label="Time">{listTimeTitle(read.ts)}</MetaRow>
        {sameSecond && <MetaRow label="Order">{SAME_SECOND}</MetaRow>}
        {read.trigger === "file" && read.cause && (
          <MetaRow label="File" mono>
            {read.cause}
          </MetaRow>
        )}
      </MetaList>
      <ul>
        {items.map((m) => (
          <li key={`${m.namespace}\n${m.memory_key}`} className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <KeyButton
              memoryKey={m.memory_key}
              onInspect={(key) => inspect(key, { agent: "*", namespace: m.namespace, from: "session" })}
            />
            {manyNamespaces && <span className="font-mono text-xs text-text-muted">{m.namespace}</span>}
            {FACTS.filter((f) => f.holds(m)).map(({ text, tip, state }) => (
              <StepBadge key={text} text={text} tip={tip} state={state} />
            ))}
          </li>
        ))}
      </ul>
      {silent > 0 && <p className="text-xs text-text-muted">{noSignal(silent, items.length)}</p>}
    </div>
  );
}

/** Which of a step's `served` memories the session reported nothing of. */
function noSignal(silent: number, served: number): string {
  if (silent < served) return `No signal on the other ${silent === 1 ? "one" : fmtInt(silent)}.`;
  return served === 1 ? "No signal on this one." : "No signal on these.";
}
