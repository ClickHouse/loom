// The Suite checks panel of a proposal's review: how the regression suite that covers the
// proposal's key went for the exact text under review, case by case, against the published
// state. Every state, count and change shown is the server's; the panel decides nothing.
import { useId, useRef, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import type { Scope, SuiteChecks } from "../../api";
import { getSuiteAt, readSuiteResults, type SuiteCaseResult, type SuiteResults } from "../../api/suiteResults";
import type { SuiteCase } from "../../api/suites";
import { NameBadge } from "../../components/AgentBadge";
import { ExternalLink } from "../../components/ui/ExternalLink";
import { ListTime } from "../../components/ui/ListTime";
import { Loading } from "../../components/ui/Loading";
import { SectionHeading } from "../../components/ui/SectionHeading";
import { docsUrl } from "../../lib/docsLinks";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { useStore } from "../../lib/state";
import { actorName } from "../../lib/tasks";
import { useOpReason } from "../../lib/useOpReason";
import { type ShowMoreRows, useShowMore } from "../../lib/useShowMore";
import { checksWords } from "./ProposalChecksCell";
import { KINDS, kindLabel } from "../../lib/suiteCaseWords";

/** The cases drawn before Show more. */
const FIRST_SHOWN = 20;

/** How one arm of a case went; a word this build does not hold shows as the server sent it. */
const OUTCOMES: Record<string, string> = { pass: "Passed", fail: "Failed", unavailable: "Could not run" };

const MUTED_LINE = "m-0 text-xs text-text-muted";
const DASH = <span className="text-text-muted">—</span>;

/** What the panel's reads answered: the results and the text of their cases, or the failure. */
interface Read {
  results: SuiteResults | null;
  cases: SuiteCase[];
  error: unknown;
}

/** A state's words and the badge state that carries them. */
type Words = { text: string; state: BadgeState };

/** A case of the deciding set with its text, when the suite's revision holds it. */
interface Row {
  result: SuiteCaseResult;
  text: SuiteCase | undefined;
}

/** Where a case sits in the table: regressed, failed, could not run, fixed, unchanged. */
function rank({ change, candidate }: SuiteCaseResult): number {
  if (change === "regressed") return 0;
  if (candidate === "fail") return 1;
  if (candidate === "unavailable" || change === "unavailable") return 2;
  return change === "fixed" ? 3 : 4;
}

/** What holds an accept of the content `r` answers for: the panel's headline when the
 *  suite is required and its checks are not satisfied, else null. */
export const requiredHold = (r: SuiteResults | null): string | null =>
  r?.covered && r.required && r.state !== "satisfied" ? headline(r).text : null;

/** The state in one badge: the list's words for it, with the revision a pass is of and
 *  what an outdated result is for. */
function headline(r: SuiteResults): Words {
  const words = checksWords(r);
  if (r.state === "satisfied") return { ...words, text: `${words.text} · revision ${fmtInt(r.revision)}` };
  if (r.state === "outdated") return { ...words, text: "Results are for other content or an earlier revision" };
  return words;
}

/** How the regression suite that covers `memoryKey` went for the content `contentSha256`
 *  names: the hash the review read with the text it shows, which an accept sends. It reads
 *  the results, then the cases of the revision they answer for. A role below admin sends
 *  no call: it reads `checks`, the state the list served on the row. A server that does not
 *  serve the results draws no panel. */
export function ProposalChecks({
  scope,
  memoryKey,
  contentSha256,
  checks,
  onResults,
}: {
  scope: Scope;
  memoryKey: string;
  contentSha256: string;
  checks: SuiteChecks;
  /** Told what the results read answered for `contentSha256`: null until it answers and
   *  when it fails. */
  onResults?: (results: SuiteResults | null, contentSha256: string) => void;
}) {
  const reason = useOpReason("knowledge.suites.results", scope.namespace);
  const [read, setRead] = useState<Read | null>(null);
  const heading = useId();
  // The newest callback, kept out of the read's dependencies.
  const report = useRef(onResults);
  report.current = onResults;

  useAbortableEffect(
    async (signal, live) => {
      setRead(null);
      report.current?.(null, contentSha256);
      if (reason) return;
      try {
        const results = await readSuiteResults(scope, memoryKey, contentSha256, { signal });
        if (live()) report.current?.(results, contentSha256);
        // The answer holds case ids and no case text: one read of the revision it names.
        const suite =
          results.covered && (results.cases ?? []).length > 0
            ? await getSuiteAt(scope, results.suite, results.revision, { signal })
            : null;
        if (live()) setRead({ results, cases: suite?.cases ?? [], error: null });
      } catch (e) {
        if (live()) setRead({ results: null, cases: [], error: e });
      }
    },
    [scope.org, scope.namespace, memoryKey, contentSha256, reason],
  );

  // The comparison is an administrator's read; the state is every reader's, from the row.
  if (reason)
    return (
      <section aria-labelledby={heading} className="mt-4">
        <SectionHeading id={heading} level={3} label="Suite checks" />
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
          <Headline words={checksWords(checks)} suite={checks.suite} revision={checks.revision} />
        </div>
      </section>
    );
  // A server a build behind does not serve the results: the review is as it was there.
  if (read?.error != null && isOpAbsent(read.error)) return null;
  const results = read?.results ?? null;
  return (
    // The heading and the section's space come with the answer. Until then only the
    // loader shows, 300 ms into the wait: a server without the read that takes longer to
    // refuse shows the loader and then nothing.
    <section aria-labelledby={read ? heading : undefined} className={read ? "mt-4" : undefined}>
      {read && <SectionHeading id={heading} level={3} label="Suite checks" />}
      {/* Mounted before the read answers, so the state is announced when it does. */}
      <div role="status" className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
        {results && !results.covered && (
          <>
            <span>No regression suite covers this key.</span>
            <SuitesLink />
          </>
        )}
        {results?.covered && <Headline words={headline(results)} suite={results.suite} revision={results.revision} />}
      </div>
      {/* The loader takes its space when it shows, 300 ms into the wait. */}
      {read === null && <Loading layout="inline" label="Loading suite checks" className="mt-4 empty:mt-0" />}
      {read?.error != null && (
        <p role="alert" className="m-0 text-sm">
          Couldn't load the suite checks: {errorLine(read.error, { read: true })}
        </p>
      )}
      {results?.covered && <Checks results={results} cases={read?.cases ?? []} />}
    </section>
  );
}

/** The state's badge, then the suite and the revision the state is of. */
function Headline({ words, suite, revision }: { words: Words; suite: string; revision: number }) {
  return (
    <>
      <Badge text={words.text} state={words.state} size="sm" ellipsisContent={false} />
      <span className="min-w-0 text-xs text-text-muted">
        Suite <span className="break-all font-mono text-text">{suite}</span>, revision {fmtInt(revision)}
      </span>
    </>
  );
}

/** Opens the Regression suites page, where a suite that covers the key is published. */
function SuitesLink() {
  const navigate = useStore((s) => s.navigate);
  return (
    <Link component="button" type="button" size="sm" onClick={() => navigate("admin:suites", { query: {} })}>
      Open Regression suites
    </Link>
  );
}

const HEADERS = [
  { label: "Case" },
  { label: "Kind", width: "130px" },
  { label: "Baseline", width: "110px" },
  { label: "Candidate", width: "110px" },
  { label: "Change", width: "130px" },
];

/** How the table's rows are told apart, and each one's toggle found. */
const ROWS: ShowMoreRows<Row, HTMLDivElement> = {
  key: (row) => row.result.case_id,
  rows: (box) =>
    [...(box?.querySelectorAll<HTMLElement>("[data-case]") ?? [])].map((el) => [el.dataset.case ?? "", el]),
};

/** Under the headline of a covered key: who recorded the deciding set, its cases, and what
 *  the suite does not check. Without a deciding set, who records one. */
function Checks({ results, cases }: { results: SuiteResults; cases: SuiteCase[] }) {
  const ids = useId();
  const [open, toggle] = useOpenCases();
  const text = new Map(cases.map((c) => [c.case_id, c]));
  // A stable sort: cases of one rank keep the server's order, by id.
  const rows: Row[] = [...(results.cases ?? [])]
    .sort((a, b) => rank(a) - rank(b))
    .map((result) => ({ result, text: text.get(result.case_id) }));
  const { shown, list, moreLabel, showMore } = useShowMore<Row, HTMLDivElement>(rows, FIRST_SHOWN, ROWS);
  const kinds = results.kinds ?? {};
  const model = results.config?.model ?? "";

  return (
    <div className="mt-2 space-y-2">
      {rows.length === 0 ? (
        // A div: Click UI draws the link's icon as one.
        <div className={MUTED_LINE}>
          <span>A runner records results.</span>{" "}
          <ExternalLink href={docsUrl("features/regression-suites.md", "record-results-from-a-runner")} size="sm">
            How a runner records results
          </ExternalLink>
        </div>
      ) : (
        <>
          <div className={`${MUTED_LINE} flex flex-wrap items-center gap-x-1.5 gap-y-1`}>
            {results.runner && (
              <>
                <span>Recorded by</span>
                <NameBadge name={actorName(results.runner)} quiet />
              </>
            )}
            {model && (
              <span>
                with <span className="break-all font-mono text-text">{model}</span>
              </span>
            )}
            <ListTime time={results.recorded_at} />
          </div>
          {results.earlier > 0 && (
            <p className={MUTED_LINE}>
              {fmtInt(results.earlier)} earlier result {results.earlier === 1 ? "set" : "sets"},{" "}
              {fmtInt(results.earlier_failed)} failed
            </p>
          )}
          <div ref={list}>
            <Table
              aria-label="Case results"
              size="sm"
              headers={HEADERS}
              rows={shown.map(({ result, text: c }, i) => {
                const isOpen = open.has(result.case_id);
                const panel = `${ids}case-${i}`;
                return {
                  id: result.case_id,
                  items: [
                    {
                      label: (
                        <div className="min-w-0">
                          {c ? (
                            <CaseToggle caseId={result.case_id} open={isOpen} panel={panel} onToggle={toggle} />
                          ) : (
                            <span className="break-all font-mono text-xs">{result.case_id}</span>
                          )}
                          {c && (
                            <p
                              className={`m-0 whitespace-pre-wrap text-xs text-text-muted wrap-anywhere ${isOpen ? "" : "line-clamp-2"}`}
                            >
                              {c.prompt}
                            </p>
                          )}
                          {c && isOpen && <CaseDetail id={panel} suiteCase={c} />}
                        </div>
                      ),
                      overflowMode: "wrap" as const,
                    },
                    { label: kindLabel(result.kind) },
                    { label: result.baseline ? (OUTCOMES[result.baseline] ?? result.baseline) : DASH },
                    { label: OUTCOMES[result.candidate] ?? result.candidate },
                    { label: <Change change={result.change} />, overflowMode: "wrap" as const },
                  ],
                };
              })}
            />
          </div>
          {moreLabel && (
            <Button type="secondary" htmlType="button" onClick={showMore}>
              {moreLabel}
            </Button>
          )}
        </>
      )}
      {KINDS.filter(([kind]) => kinds[kind] === 0).map(([kind, label]) => (
        <p key={kind} className={MUTED_LINE}>
          This suite holds no “{label}” case.
        </p>
      ))}
      <p className={MUTED_LINE}>
        A pass says the candidate did not break these cases, and nothing about other questions.
      </p>
    </div>
  );
}

/** How the candidate's outcome differs from the baseline's. Only a regression is a danger,
 *  and a case that could not run on either arm is neither fixed nor regressed. */
function Change({ change }: { change: string }) {
  if (change === "regressed") return <Badge text="Regressed" state="danger" size="sm" />;
  if (change === "fixed") return <Badge text="Fixed" state="neutral" size="sm" />;
  if (change === "unavailable") return <>Could not run</>;
  if (change === "no_baseline") return <>No baseline</>;
  if (change !== "same") return <>{change}</>;
  return (
    <span>
      Unchanged
      <span className="block text-xs text-text-muted">does not tell the two apart</span>
    </span>
  );
}

/** The ids of the cases whose rows are open, and what opens or closes one. */
function useOpenCases(): [ReadonlySet<string>, (id: string) => void] {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const toggle = (id: string) =>
    setOpen((was) => {
      const next = new Set(was);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  return [open, toggle];
}

/** A case's id as the button that opens its row. `panel` is the id of what the open row
 *  adds, and `data-case` is how the list finds the toggle of a row. */
function CaseToggle({
  caseId,
  open,
  panel,
  onToggle,
}: {
  caseId: string;
  open: boolean;
  panel: string;
  onToggle: (id: string) => void;
}) {
  return (
    <button
      type="button"
      data-case={caseId}
      aria-expanded={open}
      aria-controls={open ? panel : undefined}
      onClick={() => onToggle(caseId)}
      className="flex min-h-6 min-w-0 cursor-pointer items-center gap-1 text-left font-mono text-xs text-text underline-offset-2 hover:underline pointer-coarse:min-h-11"
    >
      <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" className="shrink-0" />
      <span className="min-w-0 break-all">{caseId}</span>
    </button>
  );
}

/** What an open row adds under its prompt: the expected behaviour or rubric and the
 *  withdrawn statement. */
function CaseDetail({ id, suiteCase: c }: { id: string; suiteCase: SuiteCase }) {
  return (
    <div id={id} className="mt-2 space-y-2">
      {c.expectation && <CaseField label="Expected behaviour or rubric">{c.expectation}</CaseField>}
      {c.withdrawn && <CaseField label="Withdrawn statement">{c.withdrawn}</CaseField>}
      {!c.expectation && !c.withdrawn && <p className={MUTED_LINE}>Nothing more is stored for this case.</p>}
    </div>
  );
}

function CaseField({ label, children }: { label: string; children: string }) {
  return (
    <div>
      <div className="text-xs text-text-muted">{label}</div>
      <p className="m-0 whitespace-pre-wrap text-sm wrap-anywhere">{children}</p>
    </div>
  );
}
