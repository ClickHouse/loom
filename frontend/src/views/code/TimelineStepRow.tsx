/**
 * TimelineStepRow — one step of a session's timeline: a code call the session made or a local
 * read or search its code hook checked. The head says when, after the session's start, and
 * what; the line under it words the hook's decision and what the agent did after an answer;
 * the open row adds the details and the whole query. Memoised: a page holds up to 200 rows of
 * badges, so its props stay stable.
 */
import { memo, useState, type ReactNode } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import type { TimelineStep } from "../../api/agentUse";
import { CopyButton } from "../../components/CopyButton";
import { ListRow, MetaList, MetaRow, TipTarget } from "../../components/ui";
import { decisionBadge, elapsedLabel, elapsedText, followBadge } from "../../lib/agentUse";
import { opWords, toolWords, type ToolKind } from "../../lib/agentUseWords";
import { parseChTime } from "../../lib/chTime";
import { fmtInt, listTimeTitle } from "../../lib/format";
import { SAME_SECOND } from "../../lib/sessionWords";

/** A query longer than this folds under "Show full query", as Recall Lab's do. */
const QUERY_FOLD_CHARS = 280;
const QUERY_HIDDEN = "query hidden: visible to its author and maintainers";
const PATH_HIDDEN = "path hidden: restricted repository";
const RESTRICTED_QUERY = "query hidden: restricted repository";

const TOOL_ICON: Record<ToolKind, IconName> = {
  read: "document",
  search: "search",
  "shell-read": "code-in-square",
  "shell-search": "code-in-square",
  tool: "code",
  other: "document",
};

export interface TimelineStepRowProps {
  step: TimelineStep;
  /** The step's name in its list, which `onToggle` takes. */
  rowKey: string;
  /** The session's start, which each step's time counts from. */
  start: string;
  /** The step's repository as "repo @ branch", or null for its repo and namespace. */
  branch: string | null;
  /** The page's steps and lane calls are on more than one namespace: each row names its repository. */
  manyRepos: boolean;
  open: boolean;
  onToggle: (rowKey: string) => void;
  /** For a step that follows an answer: when that answer was, if it is loaded, else null. */
  followAt: string | null;
  onFollow: (follows: string) => void;
  /** The timeline is compared with another session: a step only this one touched is marked. */
  comparing: boolean;
  /** A memory step happened in the same second. */
  sameSecond: boolean;
}

/** A step's open button: its time after the session's start, its icon and what it was, in two
 *  parts. On a phone the second takes a line of its own: beside the first it has no room. */
export function StepHead({
  rowKey,
  ts,
  start,
  icon,
  open,
  onToggle,
  children,
}: Pick<TimelineStepRowProps, "rowKey" | "start" | "open" | "onToggle"> & {
  ts: string;
  icon: IconName;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      data-row-open=""
      data-step={rowKey}
      aria-expanded={open}
      onClick={() => onToggle(rowKey)}
      className="list-row-open flex w-full min-w-0 items-center gap-2 text-left"
    >
      <Icon name="chevron-right" size="sm" aria-hidden="true" className={`shrink-0 ${open ? "rotate-90" : ""}`} />
      {/* A screen reader hears "12 min 4 s after the session started", not "+12:04". */}
      <time dateTime={parseChTime(ts)?.toISOString()} className="shrink-0 font-mono text-xs tabular text-text-muted">
        <span aria-hidden="true">{elapsedText(start, ts)}</span>
        <span className="sr-only">{elapsedLabel(start, ts)}</span>
      </time>
      <Icon name={icon} size="sm" aria-hidden="true" className="shrink-0 text-text-muted" />
      <span className="flex min-w-0 flex-1 flex-col sm:flex-row sm:items-center sm:gap-2">{children}</span>
    </button>
  );
}

export const TimelineStepRow = memo(function TimelineStepRow({
  step,
  rowKey,
  start,
  branch,
  manyRepos,
  open,
  onToggle,
  followAt,
  onFollow,
  comparing,
  sameSecond,
}: TimelineStepRowProps) {
  const call = step.kind === "code_call";
  const tool = toolWords(step.tool);
  const answered = followBadge(step.outcome);
  const follow = followBadge(step.follow);
  const decided = call ? null : decisionBadge(step.decision, step.reason);
  const repo = branch ? `${step.repo} @ ${branch}` : step.repo;
  return (
    <ListRow active={open}>
      <StepHead
        rowKey={rowKey}
        ts={step.ts}
        start={start}
        icon={call ? "code" : TOOL_ICON[tool.kind]}
        open={open}
        onToggle={onToggle}
      >
        <span className="shrink-0 text-sm font-semibold">{call ? opWords(step.op) : tool.words}</span>
        <span className="min-w-0 truncate text-sm">{call ? <CallQuery step={step} /> : <LocalPath step={step} />}</span>
      </StepHead>
      <div className="list-row-control mt-1 flex flex-wrap items-center gap-1.5 text-xs text-text-muted">
        {decided && <StepBadge {...decided} />}
        {follow && <StepBadge {...follow} />}
        {answered && <StepBadge {...answered} text={`outcome: ${answered.text}`} />}
        {call && (
          <span className="tabular">{`${fmtInt(step.result_count)} result${step.result_count === 1 ? "" : "s"}`}</span>
        )}
        {call && step.abstain && (
          <StepBadge
            text="abstained"
            state="warning"
            tip="The server did not stand behind the call's results, so it returned none."
          />
        )}
        {call && step.origin === "hook" && <span>through the code hook</span>}
        {comparing && step.only_here && (
          <StepBadge
            text="only in this session"
            state="neutral"
            tip="It touched a file or symbol the compared session did not."
          />
        )}
        {manyRepos && <span className="ml-auto">{repo}</span>}
      </div>
      {open && <StepDetails step={step} repo={repo} followAt={followAt} onFollow={onFollow} sameSecond={sameSecond} />}
    </ListRow>
  );
});

export function StepBadge({ text, tip, state }: { text: string; tip: string; state: BadgeState }) {
  return (
    <TipTarget tip={tip} className="list-row-control inline-flex rounded">
      <Badge text={text} state={state} size="sm" />
    </TipTarget>
  );
}

/** A code call's query on one line; hidden when the caller may not read it or its repository
 *  is restricted (a digest is stored then), and nothing when the call had none. */
function CallQuery({ step }: { step: TimelineStep }) {
  if (step.query_hidden) return <span className="italic text-text-muted">{QUERY_HIDDEN}</span>;
  if (step.redacted && step.query) return <span className="italic text-text-muted">{RESTRICTED_QUERY}</span>;
  return <>{step.query}</>;
}

/** A local step's path and the lines it read; a restricted repository's path is a digest, so
 *  it is never shown. */
function LocalPath({ step }: { step: TimelineStep }) {
  if (step.redacted) return <span className="italic text-text-muted">{PATH_HIDDEN}</span>;
  return <span className="font-mono text-xs">{pathText(step)}</span>;
}

function pathText({ path, start_line, end_line }: TimelineStep): string {
  return start_line > 0 ? `${path}:${start_line}-${end_line || start_line}` : path;
}

function StepDetails({
  step,
  repo,
  followAt,
  onFollow,
  sameSecond,
}: Pick<TimelineStepRowProps, "step" | "followAt" | "onFollow" | "sameSecond"> & { repo: string }) {
  const call = step.kind === "code_call";
  const shownQuery = call && !step.query_hidden && !step.redacted ? step.query : "";
  return (
    <div className="list-row-control mt-2 space-y-2">
      <MetaList>
        <MetaRow label="Time">{listTimeTitle(step.ts)}</MetaRow>
        {sameSecond && <MetaRow label="Order">{SAME_SECOND}</MetaRow>}
        <MetaRow label="Repository">
          {repo} <span className="font-mono text-text-muted">{step.namespace}</span>
        </MetaRow>
        {step.op && (
          <MetaRow label="Operation" mono>
            {step.op}
          </MetaRow>
        )}
        {call ? (
          <>
            {step.route && (
              <MetaRow label="Route" mono>
                {step.route}
              </MetaRow>
            )}
            {step.returned_paths.length > 0 && (
              <MetaRow label="Returned files" mono>
                <NameList names={step.returned_paths} />
              </MetaRow>
            )}
            {step.returned_ids.length > 0 && (
              <MetaRow label="Returned symbols" mono>
                <NameList names={step.returned_ids} />
              </MetaRow>
            )}
            {step.trace_run_id && (
              <MetaRow label="Trace">
                <span className="inline-flex flex-wrap items-center gap-2">
                  <span className="font-mono">{step.trace_run_id}</span>
                  <CopyButton text={step.trace_run_id} label="Copy trace id" className="shrink-0" />
                </span>
              </MetaRow>
            )}
          </>
        ) : (
          <>
            {/* The row's head cuts a long path. */}
            {step.path && !step.redacted && (
              <MetaRow label="Path" mono>
                {pathText(step)}
              </MetaRow>
            )}
            <MetaRow label="Decision" mono>
              {step.decision}
            </MetaRow>
            {step.reason && (
              <MetaRow label="Reason" mono>
                {step.reason}
              </MetaRow>
            )}
            {step.event_id && (
              <MetaRow label="Event" mono>
                {step.event_id}
              </MetaRow>
            )}
            {step.follows && (
              <MetaRow label="Follows">
                {followAt === null ? (
                  <span className="text-text-muted">an answer not on this page</span>
                ) : (
                  <Link component="button" type="button" size="sm" onClick={() => onFollow(step.follows)}>
                    {`the answer at ${followAt}`}
                  </Link>
                )}
              </MetaRow>
            )}
          </>
        )}
      </MetaList>
      {shownQuery && <FullQuery query={shownQuery} />}
    </div>
  );
}

/** The first 10 names a call returned, one a line, each once: a call lists a file once per
 *  unit it returned from it. */
function NameList({ names }: { names: readonly string[] }) {
  return (
    <ul>
      {[...new Set(names)].slice(0, 10).map((n) => (
        <li key={n} className="break-all">
          {n}
        </li>
      ))}
    </ul>
  );
}

function FullQuery({ query }: { query: string }) {
  const [full, setFull] = useState(false);
  const long = query.length > QUERY_FOLD_CHARS;
  return (
    <div className="text-sm">
      <div className="break-words whitespace-pre-wrap">
        {long && !full ? `${query.slice(0, QUERY_FOLD_CHARS)}…` : query}
      </div>
      {long && (
        <Button type="empty" htmlType="button" onClick={() => setFull((v) => !v)} className="mt-0.5">
          {full ? "Show less" : `Show full query (${query.length.toLocaleString()} chars)`}
        </Button>
      )}
    </div>
  );
}
