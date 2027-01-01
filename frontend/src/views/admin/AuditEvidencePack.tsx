// Audit log → Evidence pack: an org's evidence pack for a window. Check asks
// `compliance.export` for the plan (the window as covered, each file's size estimate, the
// role's fixed sentence); Export evidence pack streams the zip the plan names into a file.
// Export posts the body Check estimated: any change to the window, the sections or the
// read-rows switch clears the estimate, so the window is always shown before a download.
import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Switch } from "@clickhouse/click-ui/Switch";
import {
  compliancePack,
  compliancePlan,
  SECTIONS,
  type ComplianceExportOutput,
  type Section,
} from "../../api/compliance";
import { DateRange, type DayRange } from "../../components/DateRange";
import { Alert } from "../../components/ui/Alert";
import {
  cliCommand,
  defaultDays,
  endsWhole,
  packFilename,
  packTail,
  readableBytes,
  utcMinute,
  windowOf,
} from "../../lib/compliance";
import { ApiError } from "../../lib/errors";
import { errorLine, isRolloutIncomplete, ROLLOUT_LINE } from "../../lib/errorWords";
import { openFileSink, SinkTooLarge, type FileSink } from "../../lib/fileSink";
import { isOpAbsent } from "../../lib/opAbsent";

export const EMPTY_LINE = "Choose a window to export what your reads show for it.";
export const ESTIMATING = "Estimating…";
export const INCOMPLETE = "The export stopped before it finished; the file is incomplete and will not verify.";
export const NOT_OPENED = "This browser couldn't open that file to write the pack.";
const BAD_WINDOW = "Choose a start day on or before the end day.";
// Each file of a pack under the words the form names it by: a section's checkbox, or the
// read rows' switch.
const FILE_LABELS: Record<Section | "reads", string> = {
  audit: "Audit log",
  reads_summary: "Read receipts, summarized by day",
  reads: "Read receipts, one per line",
  erasures: "Erasures",
  grants: "Grants",
  bots: "Bots and delegations",
  credentials: "Credentials",
  governance: "Sources, retention and legal holds",
  residency: "Where the data is kept",
  canaries: "Security canary checks",
};

function fileLabel(name: string): string {
  return Object.hasOwn(FILE_LABELS, name) ? FILE_LABELS[name as keyof typeof FILE_LABELS] : name;
}

type Check =
  | { state: "idle" }
  | { state: "estimating" }
  | { state: "done"; plan: ComplianceExportOutput }
  | { state: "failed"; error: unknown };

type Export =
  | { state: "idle" }
  | { state: "writing"; written: number }
  | { state: "done"; written: number; filename: string }
  | { state: "failed"; message: string };

/** The line a refused Check or Export shows: the upgrade line for a server that does not
 *  serve the op yet, else the error with its request id. Check only estimates, so its line
 *  is a read's; a Check refused as too large adds each file's size under it. */
function checkOrExportLine(error: unknown, action: "check" | "export"): string {
  if (isRolloutIncomplete(error) || isOpAbsent(error)) return ROLLOUT_LINE;
  return errorLine(error, { bare: false, read: action === "check" });
}

function sizesOf(error: unknown): [string, number][] {
  if (!(error instanceof ApiError) || error.detail.reason !== "pack_too_large") return [];
  const sections = error.detail.sections;
  if (!sections || typeof sections !== "object") return [];
  return Object.entries(sections as Record<string, unknown>).flatMap(([k, v]) =>
    typeof v === "number" ? [[k, v] as [string, number]] : [],
  );
}

export function AuditEvidencePack({ org }: { org: string }) {
  const [days, setDays] = useState<DayRange>(() => defaultDays());
  const [sections, setSections] = useState<Section[]>([...SECTIONS]);
  const [readRows, setReadRows] = useState(false);
  const [check, setCheck] = useState<Check>({ state: "idle" });
  const [exported, setExported] = useState<Export>({ state: "idle" });
  const checking = useRef<AbortController | null>(null);
  const writing = useRef<AbortController | null>(null);
  const span = windowOf(days.from, days.to);

  // Leaving the tab ends what it runs.
  useEffect(
    () => () => {
      checking.current?.abort();
      writing.current?.abort();
    },
    [],
  );

  /** A change to what Check estimated clears the estimate: Export waits for a new Check. */
  const changed = () => {
    checking.current?.abort();
    checking.current = null;
    setCheck({ state: "idle" });
    setExported({ state: "idle" });
  };

  const runCheck = () => {
    if (!span || sections.length === 0) return;
    const ctrl = new AbortController();
    checking.current = ctrl;
    setCheck({ state: "estimating" });
    setExported({ state: "idle" });
    const ordered = SECTIONS.filter((s) => sections.includes(s));
    // Every section chosen sends none, so each server applies its own default: during a
    // rollout, a replica of an older build refuses a section it does not know.
    const chosen = ordered.length < SECTIONS.length ? { sections: ordered } : {};
    compliancePlan({ org, since: span.since, until: span.until, ...chosen, read_rows: readRows }, ctrl.signal).then(
      (plan) => {
        if (checking.current === ctrl) setCheck({ state: "done", plan });
      },
      (error: unknown) => {
        if (checking.current === ctrl && !ctrl.signal.aborted) setCheck({ state: "failed", error });
      },
    );
  };

  const cancelCheck = () => {
    checking.current?.abort();
    checking.current = null;
    setCheck({ state: "idle" });
  };

  const runExport = async (plan: ComplianceExportOutput) => {
    const filename = packFilename(plan.org, plan.since, plan.until);
    const command = cliCommand(days.from, days.to, plan.stream.body);
    let sink: FileSink | null;
    try {
      sink = await openFileSink(filename, { cliCommand: command, type: "application/zip" });
    } catch {
      // The picker failed, or the file chosen cannot be written (locked, or not allowed).
      setExported({ state: "failed", message: `${NOT_OPENED} Choose another file, or run ${command}` });
      return;
    }
    if (!sink) return;
    const ctrl = new AbortController();
    writing.current = ctrl;
    setExported({ state: "writing", written: 0 });
    let started = false;
    try {
      const response = await compliancePack(plan, ctrl.signal);
      started = true;
      const reader = response.body?.getReader();
      if (!reader) throw new Error(INCOMPLETE);
      let tail: Uint8Array = new Uint8Array(0);
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        await sink.write(value);
        tail = packTail(tail, value);
        if (writing.current === ctrl) setExported({ state: "writing", written: sink.written });
      }
      // A body that ended cleanly but short, as a proxy may end a cut stream, is no pack.
      if (!endsWhole(tail)) throw new Error(INCOMPLETE);
      await sink.close();
      if (writing.current === ctrl) setExported({ state: "done", written: sink.written, filename });
    } catch (error) {
      const cancelled = ctrl.signal.aborted;
      // A failed write leaves the response unread: ending the request stops the pack on the
      // server and frees the org's export for the next one, the CLI command's included.
      ctrl.abort();
      await sink.abort();
      if (writing.current !== ctrl) return;
      if (cancelled) setExported({ state: "idle" });
      else if (error instanceof SinkTooLarge)
        setExported({ state: "failed", message: `This pack is larger than this browser can hold; run ${command}` });
      else setExported({ state: "failed", message: started ? INCOMPLETE : checkOrExportLine(error, "export") });
    } finally {
      if (writing.current === ctrl) writing.current = null;
    }
  };

  const cancelExport = () => {
    writing.current?.abort();
  };

  const estimating = check.state === "estimating";
  const busy = estimating || exported.state === "writing";
  const plan = check.state === "done" ? check.plan : null;
  return (
    <div className="flex flex-col gap-4 max-w-[72ch]">
      <DateRange
        label="Window"
        value={days}
        error={span ? null : BAD_WINDOW}
        disabled={busy}
        onChange={(next) => {
          setDays(next);
          changed();
        }}
      />
      <fieldset aria-label="Sections" className="m-0 flex flex-col gap-2 border-0 p-0">
        {SECTIONS.map((s) => (
          <Checkbox
            key={s}
            label={FILE_LABELS[s]}
            checked={sections.includes(s)}
            disabled={busy}
            onCheckedChange={(c) => {
              setSections((now) => (c === true ? [...now, s] : now.filter((x) => x !== s)));
              changed();
            }}
          />
        ))}
        <Switch
          label="Include read-audit rows"
          checked={readRows}
          disabled={busy}
          onCheckedChange={(c) => {
            setReadRows(c === true);
            changed();
          }}
        />
      </fieldset>
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="secondary"
          htmlType="button"
          label="Check"
          disabled={busy || !span || sections.length === 0}
          onClick={runCheck}
        />
        <Button
          type="primary"
          htmlType="button"
          label="Export evidence pack"
          disabled={busy || !plan}
          onClick={() => plan && void runExport(plan)}
        />
        {estimating && <Button type="secondary" htmlType="button" label="Cancel" onClick={cancelCheck} />}
        {exported.state === "writing" && (
          <Button type="secondary" htmlType="button" label="Cancel" onClick={cancelExport} />
        )}
      </div>
      <div role="status" aria-live="polite" className="text-sm">
        {estimating && <p className="m-0 text-text-muted">{ESTIMATING}</p>}
        {exported.state === "writing" && (
          <p className="m-0 text-text-muted tabular">{readableBytes(exported.written)} written</p>
        )}
        {exported.state === "done" && (
          <p className="m-0">
            Wrote {exported.filename} ({readableBytes(exported.written)}).
          </p>
        )}
      </div>
      {check.state === "idle" && <p className="m-0 text-sm text-text-muted">{EMPTY_LINE}</p>}
      {check.state === "failed" && (
        <Alert
          state="danger"
          size="small"
          role="alert"
          showIcon={false}
          text={
            <>
              {checkOrExportLine(check.error, "check")}
              {sizesOf(check.error).length > 0 && (
                <ul className="m-0 pl-4">
                  {sizesOf(check.error).map(([s, n]) => (
                    <li key={s}>
                      {fileLabel(s)}: about {readableBytes(n)}
                    </li>
                  ))}
                </ul>
              )}
            </>
          }
        />
      )}
      {exported.state === "failed" && (
        <Alert state="danger" size="small" role="alert" text={exported.message} showIcon={false} />
      )}
      {plan && (
        <section aria-label="Estimate" className="flex flex-col gap-2 text-sm">
          <p className="m-0">
            From {utcMinute(plan.since)} to {utcMinute(plan.until)}, the end excluded.
          </p>
          <ul className="m-0 pl-4">
            {plan.sections.map((s) => (
              <li key={s.section}>
                {fileLabel(s.section)}: about {readableBytes(s.bytes)}
              </li>
            ))}
          </ul>
          <p className="m-0 tabular">
            About {readableBytes(plan.estimated_bytes)} of at most {readableBytes(plan.max_bytes)}.
          </p>
          <p className="m-0 text-text-muted">{plan.scope_statement}</p>
        </section>
      )}
      <p className="m-0 text-xs text-text-muted">
        Check a downloaded pack offline: <code>loom compliance verify &lt;file&gt;</code>
      </p>
    </div>
  );
}
