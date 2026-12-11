import { type MouseEvent, type ReactNode, useEffect, useId, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import {
  ApiError,
  getRevisionRuns,
  type RevisionRunsKind,
  type RevisionRunsListedRun,
  type RevisionRunsResponse,
  type RevisionRunsRevision,
} from "../api";
import { Chip, ExternalLink, ListTime, Loading, SectionHeading } from "../components/ui";
import { docsUrl } from "../lib/docsLinks";
import { fmtDuration } from "../lib/duration";
import { errorLine } from "../lib/errorWords";
import { useFold } from "../lib/folds";
import { fmtInt } from "../lib/format";
import { isModifiedClick } from "../lib/graphLink";
import { isOpAbsent } from "../lib/opAbsent";
import { runNamespaces } from "../lib/runNamespaces";
import { navigationHref, useIdentity, useStore, type View } from "../lib/state";
import { useOpReason } from "../lib/useOpReason";

const TITLE = "Served revisions";
/** The windows the control offers, in days; the section opens on the middle one. */
const WINDOWS = [7, 30, 90] as const;
const FIRST_WINDOW = 30;
const DAY_MS = 86_400_000;
const NONE: readonly string[] = [];
/** What the server's refusal of the run rows over their ceiling names as the way to ask for less. */
const FEWER_RUN_NAMESPACES = "fewer run namespaces";

type Load =
  | { at: "loading" }
  | { at: "absent" }
  // `again`: reading once more can answer; a refusal of the read as it was asked cannot.
  | { at: "failed"; line: string; again: boolean }
  // `dropped`: the read named other namespaces, the server refused it, and this answer is
  // the read of the item's namespace alone, with how many it dropped and the server's words.
  | { at: "ready"; answer: RevisionRunsResponse; dropped: { names: number; message: string } | null };

/** The server refused a read because of the run namespaces it named: it may not read one of
 *  them, or their run rows are more than one request reads. */
function refusedRunNamespaces(e: unknown): e is ApiError {
  if (!(e instanceof ApiError)) return false;
  return e.status === 403 || (e.status === 422 && e.serverMessage.includes(FEWER_RUN_NAMESPACES));
}

const namespaces = (n: number) => (n === 1 ? "namespace" : "namespaces");

/**
 * The revisions of one memory, document or skill that reads were served, with the runs
 * behind each: the answer of `run.revision_runs`, read when the section mounts and when
 * its window changes. Every count, flag and sentence about the record is the server's; the
 * section's own words are its states, the standing line and the two lines on namespaces.
 * The read names the other namespaces the signed-in person can read, so the runs stored
 * there are graded too; refused for them, it is made again for the item's namespace alone.
 * `note` is a line under the table. `onAbsent` runs when the server does not know the
 * read: the section then draws nothing. It writes nothing.
 */
export function ServedRevisions({
  namespace,
  kind,
  itemKey,
  note,
  onAbsent,
}: {
  namespace: string;
  kind: RevisionRunsKind;
  itemKey: string;
  note?: string;
  onAbsent?: () => void;
}) {
  const { org } = useIdentity();
  const reason = useOpReason("run.revision_runs", namespace);
  const [days, setDays] = useState<number>(FIRST_WINDOW);
  const [load, setLoad] = useState<Load>({ at: "loading" });
  // The first answer or refusal has landed: the window control stays from then on.
  const [answered, setAnswered] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const mine = useStore((s) => s.myNamespaces);
  const { names, leftOut } = useMemo(() => runNamespaces(mine, namespace), [mine, namespace]);
  // One read for each set of names: the rows reload with the same names more often than not.
  const sent = names.join("\n");
  const absent = useRef(onAbsent);
  absent.current = onAbsent;
  // `attempt` is a dependency so that Try again reads once more.
  useEffect(() => {
    if (reason) return;
    let live = true;
    setLoad({ at: "loading" });
    const since = new Date(Date.now() - days * DAY_MS).toISOString();
    const named = sent ? sent.split("\n") : NONE;
    const read = (runNamespaces: readonly string[]) =>
      getRevisionRuns({ org, namespace }, { kind, key: itemKey, since, runNamespaces });
    let dropped: { names: number; message: string } | null = null;
    read(named)
      .catch((e: unknown) => {
        if (named.length === 0 || !refusedRunNamespaces(e)) throw e;
        dropped = { names: named.length, message: e.serverMessage || errorLine(e, { read: true }) };
        return read(NONE);
      })
      .then((answer) => {
        if (!live) return;
        setLoad({ at: "ready", answer, dropped });
        setAnswered(true);
      })
      .catch((e: unknown) => {
        if (!live) return;
        if (isOpAbsent(e)) {
          setLoad({ at: "absent" });
          absent.current?.();
          return;
        }
        // The server's own words for a read it will not make as asked: they say how to narrow it.
        const refusal = e instanceof ApiError && e.status === 422 ? e.serverMessage : "";
        setLoad({ at: "failed", line: refusal || errorLine(e, { read: true }), again: !refusal });
        setAnswered(true);
      });
    return () => {
      live = false;
    };
  }, [org, namespace, kind, itemKey, days, sent, attempt, reason]);

  if (reason) return <p className="m-0 text-xs text-text-muted">{reason}</p>;
  // A server a release behind: no line stands where the section would be.
  if (load.at === "absent") return null;
  return (
    <div className="space-y-2 text-sm">
      {answered && (
        <ButtonGroup
          aria-label="Window"
          selected={String(days)}
          onClick={(value) => setDays(Number(value))}
          options={WINDOWS.map((d) => ({ value: String(d), label: `${d} days` }))}
        />
      )}
      {load.at === "loading" && <Loading layout="inline" label="Loading served revisions" />}
      {load.at === "failed" && (
        <div className="space-y-2">
          <div role="alert" className="text-xs text-text-muted wrap-anywhere">
            {load.again ? `Couldn't load served revisions: ${load.line}` : load.line}
          </div>
          {load.again && (
            <Button type="secondary" htmlType="button" onClick={() => setAttempt((n) => n + 1)}>
              Try again
            </Button>
          )}
        </div>
      )}
      {load.at === "ready" && (
        <Answer
          answer={load.answer}
          kind={kind}
          namespace={namespace}
          days={days}
          dropped={load.dropped}
          leftOut={leftOut}
          note={note}
        />
      )}
    </div>
  );
}

function Answer({
  answer,
  kind,
  namespace,
  days,
  dropped,
  leftOut,
  note,
}: {
  answer: RevisionRunsResponse;
  kind: RevisionRunsKind;
  namespace: string;
  days: number;
  dropped: { names: number; message: string } | null;
  leftOut: number;
  note?: string;
}) {
  const listed = answer.revisions.length;
  const memory = kind === "memory";
  const skill = kind === "skill";
  const columns = skill ? 3 : memory ? 8 : 6;
  return (
    <div className="space-y-2">
      {answer.statement && <p className="m-0 wrap-anywhere">{answer.statement}</p>}
      {!answer.found && <p className="m-0">{`No served read recorded in the last ${days} days.`}</p>}
      {skill && answer.found && (
        <p className="m-0 text-xs text-text-muted">
          The fetch counts above come from the skill's own fetch record; this table comes from the read record, so the
          two can differ.
        </p>
      )}
      {answer.found && (
        <div className="rounded-lg border border-border overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">{TITLE}</caption>
            <thead>
              <tr>
                <th scope="col">Versions</th>
                {memory && <th scope="col">Written</th>}
                {!skill && <th scope="col">First served</th>}
                {!skill && <th scope="col">Last served</th>}
                <th scope="col">Runs</th>
                <th scope="col">Grades</th>
                {memory && <th scope="col">Reliance</th>}
                {!skill && <th scope="col">Readers</th>}
              </tr>
            </thead>
            <tbody>
              {answer.revisions.map((revision, i) => (
                // The list never reorders: a revision has no id of its own on the wire.
                <RevisionRows key={i} revision={revision} kind={kind} namespace={namespace} columns={columns} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {answer.truncated && (
        <p className="m-0 text-xs text-text-muted">
          The oldest served versions in this window were cut from this read. Choose a shorter window to see every
          revision in it.
        </p>
      )}
      {answer.revisions_total != null && answer.revisions_total > listed && (
        <p className="m-0 text-xs text-text-muted">
          {`Showing the ${fmtInt(listed)} most recently served of ${fmtInt(answer.revisions_total)} revisions.`}
        </p>
      )}
      {dropped && (
        <p className="m-0 text-xs text-text-muted wrap-anywhere">
          {`Runs stored in ${fmtInt(dropped.names)} other ${namespaces(dropped.names)} were not read: ${dropped.message}`}
        </p>
      )}
      {leftOut > 0 && (
        <p className="m-0 text-xs text-text-muted">
          {`Runs stored in ${fmtInt(leftOut)} more ${namespaces(leftOut)} you can read were not looked for.`}
        </p>
      )}
      <p className="m-0 text-xs text-text-muted">A read with no record here may still have happened.</p>
      {note && <p className="m-0 text-xs text-text-muted">{note}</p>}
    </div>
  );
}

/** Counts under their labels, as the server sent them: a dash for one it sent none of. */
function Counts({ of }: { of: [string, number | null | undefined][] }) {
  return (
    <span className="flex flex-wrap gap-x-3 tabular-nums">
      {of.map(([label, n]) => (
        <span key={label} className="whitespace-nowrap">
          {label} {n == null ? "—" : fmtInt(n)}
        </span>
      ))}
    </span>
  );
}

/** What names a revision in its row: its versions, or why it has none. */
function revisionName(revision: RevisionRunsRevision): { text: string; mono: boolean; hint?: string } {
  if (!revision.revision_recorded) return { text: "Revision not recorded", mono: false };
  if (revision.versions.length > 0) return { text: revision.versions.join(", "), mono: true };
  return { text: "No version recorded", mono: false, hint: "It cannot be named in a comparison." };
}

/** One revision: its counts, then the server's sentence and flags under them. A revision
 *  with runs or problem reports to list unfolds to them. */
function RevisionRows({
  revision,
  kind,
  namespace,
  columns,
}: {
  revision: RevisionRunsRevision;
  kind: RevisionRunsKind;
  namespace: string;
  columns: number;
}) {
  const [open, setOpen] = useState(false);
  const details = useId();
  const memory = kind === "memory";
  const skill = kind === "skill";
  const name = revisionName(revision);
  const elsewhere = revision.runs > 0 && revision.runs_readable === 0;
  const unfolds = revision.runs_listed.length > 0 || elsewhere || !!revision.reports;
  const label = <span className={name.mono ? "font-mono break-all" : ""}>{name.text}</span>;
  return (
    <>
      <tr>
        <th scope="row" className="font-normal">
          {unfolds ? (
            <button
              type="button"
              aria-expanded={open}
              aria-controls={details}
              onClick={() => setOpen(!open)}
              className="inline-flex items-center gap-1 text-left cursor-pointer"
            >
              <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
              {label}
            </button>
          ) : (
            label
          )}
          {name.hint && <div className="text-xs text-text-muted">{name.hint}</div>}
        </th>
        {memory && <td>{revision.written_at ? <ListTime time={revision.written_at} quiet /> : "—"}</td>}
        {!skill && (
          <td>
            <ListTime time={revision.first_served_at} quiet />
          </td>
        )}
        {!skill && (
          <td>
            <ListTime time={revision.last_served_at} quiet />
          </td>
        )}
        <td className="tabular-nums">{fmtInt(revision.runs)}</td>
        <td>
          <Counts
            of={[
              ["Pass", revision.grades.pass],
              ["Fail", revision.grades.fail],
              ["Ungraded", revision.grades.ungraded],
            ]}
          />
        </td>
        {memory && (
          <td>
            <Counts
              of={[
                ["Reported", revision.reported],
                ["Retrieved only", revision.retrieved_only],
                ["Unknown", revision.reliance_unknown],
              ]}
            />
          </td>
        )}
        {!skill && <td className="tabular-nums">{fmtInt(revision.readers)}</td>}
      </tr>
      <tr>
        <td colSpan={columns} className="border-b border-border">
          <div className="space-y-1.5 text-xs">
            <p className="m-0 text-text-muted wrap-anywhere">{revision.statement}</p>
            {revision.flags.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {revision.flags.map((flag) => (
                  <Chip key={flag.code} label={flag.title} />
                ))}
              </div>
            )}
            {open && (
              <div id={details} className="space-y-2 pt-1">
                {elsewhere && (
                  // A div: Click UI's link draws its icon in one, which a paragraph cannot hold.
                  <div>
                    The runs of this revision are stored where this read did not look.{" "}
                    <ExternalLink
                      href={docsUrl("features/runs.md", "runs-stored-where-the-call-did-not-read")}
                      size="sm"
                    >
                      Runs stored where the call did not read
                    </ExternalLink>
                  </div>
                )}
                {revision.runs_listed.length > 0 && (
                  <ul aria-label="Runs" className="m-0 list-none space-y-1 p-0">
                    {revision.runs_listed.map((run) => (
                      <ListedRun key={`${run.namespace}/${run.run_id}`} run={run} home={namespace} memory={memory} />
                    ))}
                  </ul>
                )}
                {revision.reports && (
                  <Reports
                    reports={revision.reports}
                    resolved={revision.resolved_reports ?? NONE}
                    namespace={namespace}
                  />
                )}
              </div>
            )}
          </div>
        </td>
      </tr>
    </>
  );
}

/** A link to a page of the dashboard in `namespace`: a plain click moves there, a modified
 *  one (a new tab or window) is the browser's. */
function PageLink({
  view,
  query,
  namespace,
  children,
}: {
  view: View;
  query: Record<string, string>;
  namespace: string;
  children: ReactNode;
}) {
  const navigate = useStore((s) => s.navigate);
  return (
    <Link
      href={navigationHref(view, query, namespace)}
      size="sm"
      weight="mono"
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        navigate(view, { query, namespace });
      }}
    >
      {children}
    </Link>
  );
}

/** One readable run: its id as the link to it on the Runs page, where it is stored when
 *  that is not the item's namespace, then its status, grade and duration. For a memory,
 *  whether the run reported the key, under the Reliance column's labels. */
function ListedRun({ run, home, memory }: { run: RevisionRunsListedRun; home: string; memory: boolean }) {
  return (
    <li className="flex flex-wrap items-baseline gap-x-2 wrap-anywhere">
      <PageLink view="runs" query={{ run: run.run_id }} namespace={run.namespace}>
        {run.run_id}
      </PageLink>
      {run.namespace !== home && <span className="font-mono text-text-muted">{run.namespace}</span>}
      <span>{run.status}</span>
      {run.grade ? (
        <span className="inline-flex flex-wrap items-baseline gap-x-1">
          <span>{`${run.grade} by ${run.grade_source}`}</span>
          <ListTime time={run.graded_at} quiet />
        </span>
      ) : (
        <span className="text-text-muted">Ungraded</span>
      )}
      <span className="tabular-nums">{fmtDuration(run.duration_ms)}</span>
      {memory && (
        <span className="text-text-muted">
          {run.reported == null ? "Unknown" : run.reported ? "Reported" : "Retrieved only"}
        </span>
      )}
    </li>
  );
}

/** The problem reports that name a revision and those it resolved, each id as the link to
 *  the report in the Review queue's Reports tab. Drawn only where the server sent them. */
function Reports({
  reports,
  resolved,
  namespace,
}: {
  reports: { open: number; closed: number; ids: string[] };
  resolved: readonly string[];
  namespace: string;
}) {
  const links = (ids: readonly string[], label: string) => (
    <ul aria-label={label} className="m-0 flex list-none flex-wrap gap-x-3 gap-y-1 p-0">
      {ids.map((id) => (
        <li key={id}>
          <PageLink view="admin:review_queue" query={{ tab: "reports", report: id }} namespace={namespace}>
            {id}
          </PageLink>
        </li>
      ))}
    </ul>
  );
  return (
    <div className="space-y-1">
      <p className="m-0">{`Problem reports: ${fmtInt(reports.open)} open, ${fmtInt(reports.closed)} closed`}</p>
      {reports.ids.length > 0 && links(reports.ids, "Problem reports")}
      {resolved.length > 0 && (
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span>Resolved by this revision:</span>
          {links(resolved, "Resolved by this revision")}
        </div>
      )}
    </div>
  );
}

/**
 * "Served revisions" as a section of a page: a heading folded until a person opens it,
 * remembered by the browser. The read is made when the fold first opens, and nothing is
 * drawn once the server has answered that it does not know the read.
 */
export function ServedRevisionsSection({
  namespace,
  kind,
  itemKey,
  note,
}: {
  namespace: string;
  kind: RevisionRunsKind;
  itemKey: string;
  note?: string;
}) {
  const [open, toggle] = useFold("served_revisions");
  // The body stays mounted once opened: folding the section again keeps its answer.
  const [opened, setOpened] = useState(open);
  const [absent, setAbsent] = useState(false);
  const heading = useId();
  const body = useId();
  if (absent) return null;
  return (
    <section aria-labelledby={heading} className="border-t border-border pt-2">
      <SectionHeading
        id={heading}
        level={3}
        label={TITLE}
        fold={{
          open,
          onToggle: () => {
            setOpened(true);
            toggle();
          },
          controls: body,
        }}
      />
      <div id={body} hidden={!open}>
        {opened && (
          <ServedRevisions
            namespace={namespace}
            kind={kind}
            itemKey={itemKey}
            note={note}
            onAbsent={() => setAbsent(true)}
          />
        )}
      </div>
    </section>
  );
}
