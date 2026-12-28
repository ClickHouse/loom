import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { withRequestBound } from "../../api";
import {
  isOrgScope,
  type OntologyFileFormat,
  type OntologyPlan,
  type PlanAction,
  type PlanRequest,
  type PlanRow,
  planOntology,
  scopeWords,
} from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, ChoiceGroup, type ChoiceOption, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { termKey } from "../../flows/TermDialog";
import { docsCount, docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { andList, fmtInt } from "../../lib/format";
import { useUnmountSignal } from "../../lib/hooks";
import { applyRetried, fileBusySeconds, leaseBusy, refusedRows } from "../../lib/ontologyRefusals";
import { isOpAbsent } from "../../lib/opAbsent";
import { wait } from "../../lib/wait";
import {
  ReviewTable,
  addsType,
  appliedWords,
  blockers,
  type Choices,
  chosen,
  focusFirstRow,
  planSummary,
  reviewable,
  showRows,
  typesAfter,
  withRefusedRows,
  writes,
} from "./ReviewTable";
import { mibUp, PLAN_LIMIT_MIB, PLAN_MAX_BYTES } from "./planLimit";
import { confirmApplyReach } from "./ReachConfirm";
import { SourceView } from "./SourceView";

type Mode = NonNullable<PlanRequest["mode"]>;
const MODES: ChoiceOption<Mode>[] = [
  { value: "create_update", label: docsText("ui.structure.review.mode_update") },
  { value: "create_only", label: docsText("ui.structure.review.mode_create") },
];

interface Picked {
  name: string;
  text: string;
  format: OntologyFileFormat;
}

/** What a plan is made with: the file and the controls above the table. */
interface Controls {
  file: Picked;
  base: Picked | null;
  mode: Mode;
  prune: boolean;
  retarget: boolean;
}

/** The controls of a first file, before any is changed. */
const FIRST: Omit<Controls, "file"> = { base: null, mode: "create_update", prune: false, retarget: false };

const planRequest = (c: Controls): PlanRequest => ({
  document: c.file.text,
  format: c.file.format,
  base: c.base?.text,
  mode: c.mode,
  prune: c.prune,
  retarget: c.retarget,
});

const formatOf = (name: string): OntologyFileFormat => (name.toLowerCase().endsWith(".json") ? "json" : "yaml");
/** The files a picker offers: the earlier version is read in the file's format. */
const ACCEPT: Record<OntologyFileFormat, string> = {
  yaml: ".yaml,.yml,application/yaml,text/yaml",
  json: ".json,application/json",
};

/** How many retired terms the prune confirm names before "and 2 more". */
const PRUNE_NAMED = 5;

/** "Retires deal, old and legacy.": the terms a prune retires, the first few by name, in the
 *  order the table lists them. */
function retiresWords(rows: readonly PlanRow[]): string {
  const names = rows.map((r) => r.name);
  if (names.length <= PRUNE_NAMED) return docsText("ui.structure.review.prune_names", { names: andList(names) });
  return docsText("ui.structure.review.prune_names_more", {
    names: names.slice(0, PRUNE_NAMED).join(", "),
    n: fmtInt(names.length - PRUNE_NAMED),
  });
}

/** A refusal of a document itself: its line, when it has one, and which document it is
 *  in, the file or the earlier version (`base`). */
function documentFault(err: unknown): { text: string; line: number; inBase: boolean } | null {
  if (!(err instanceof ApiError) || err.detail.reason !== "document_invalid") return null;
  return { text: err.serverMessage, line: Number(err.detail.line) || 0, inBase: err.detail.document === "base" };
}

/**
 * Apply file, from the toolbar's More menu or the first-run block: a loom-ontology/1 file
 * planned against the namespace (`namespace.plan_ontology`) and shown in the review table,
 * then applied as that plan's request with its `expect` (`namespace.apply_ontology`), so it
 * writes exactly what the table shows. Mode, Prune, a base and Apply to this namespace
 * anyway re-plan, and only the latest plan's answer is shown; the controls show the request
 * of the plan in the table, which a re-plan that fails puts them back to, and Retry sends
 * the failed one again. A resolution, Keep Loom's and Skip refused are sent with Apply. A
 * viewer previews: Apply is unavailable with the apply op's role reason. No `source` is
 * sent: a file record is for a file a repository keeps, which the CI workflow applies. A
 * busy server is tried once more after its wait while planning; an apply that meets another
 * save's claim on the vocabulary is sent once more after 1 s. A plan that retires more terms
 * with Prune ticked is shown under its Retire rows, then its count and first names asked,
 * with Apply waiting for the answer; a later plan closes that question as it is asked. Skip
 * refused is offered while another row writes. An apply refused for terms changed since the
 * preview, or refused now, shows those terms as the server planned them now, to be chosen
 * again or skipped, and the next apply expects them as Loom holds them now. A plan with no
 * row to review says the file changes nothing. The earlier version is read in the file's
 * format: a file picked in the other format drops it. A document fault shows the faulty line
 * in the document that holds it. At the org scope Apply first confirms where what it sends
 * reaches, or plans again when it changes nothing now; a sent apply holds the dialog open
 * until it answers.
 */
export function ApplyFileDialog({
  scope,
  applyReason,
  onApplied,
  onClose,
}: {
  scope: { org: string; namespace: string };
  /** The role reason Apply is unavailable with; null for an admin. */
  applyReason: string | null;
  onApplied: (said: string) => void;
  onClose: () => void;
}) {
  const where = scopeWords(scope);
  // The request of the latest plan, set as it is asked for.
  const [controls, setControls] = useState<Controls | null>(null);
  const [plan, setPlan] = useState<OntologyPlan | null>(null);
  // The request `plan` answered, which Apply sends: the table's `expect` covers only it.
  const [shown, setShown] = useState<Controls | null>(null);
  // A plan that retires more terms with Prune ticked, in the table while its count is asked,
  // so the person sees the terms behind the question.
  const [asking, setAsking] = useState<{ plan: OntologyPlan; made: Controls } | null>(null);
  const [choices, setChoices] = useState<Choices>(() => new Map());
  const [filter, setFilter] = useState<PlanAction | null>(null);
  // What runs now ("Checking ontology.yaml…"); empty once a plan answers or fails, when the
  // status line says the plan in the table.
  const [status, setStatus] = useState("");
  // The latest plan's failure: with a plan in the table, the controls show that plan again.
  const [planError, setPlanError] = useState<unknown>(null);
  // A picked file refused before any plan, for its size or format: no plan failed.
  const [pickError, setPickError] = useState<string | null>(null);
  // `reach`: the failure is the org apply's reach plan, a read, so nothing was applied.
  const [applyError, setApplyError] = useState<{ err: unknown; reach: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  // While the org apply's reach is read. The status line says so: a screen reader hears the
  // dialog's status region, not the app's, which the modal hides.
  const [checking, setChecking] = useState(false);
  // While the latest plan runs or its prune count is asked. Apply and Skip refused wait for
  // it: its answer replaces the table they send.
  const [planning, setPlanning] = useState(false);
  // The terms an apply refused as changed since the preview, and the plan that lists them: the
  // status line counts them while that plan is in the table, after a failed re-plan too.
  const [changedSince, setChangedSince] = useState<{ plan: OntologyPlan; n: number } | null>(null);
  // The latest plan asked for, aborted when a later one is asked or the dialog goes: an earlier
  // plan's request is cancelled, its answer dropped and its prune confirm closed, so the table,
  // the controls and the question follow the change made last.
  const latestPlan = useRef<AbortController | null>(null);
  useEffect(() => () => latestPlan.current?.abort(), []);
  // The retire count of the plan shown with Prune ticked, which the person agreed to.
  const agreed = useRef(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const baseInput = useRef<HTMLInputElement>(null);
  const baseButton = useRef<HTMLButtonElement>(null);
  const summary = useRef<HTMLParagraphElement>(null);
  const primary = useRef<HTMLButtonElement>(null);
  // Aborted as the dialog goes: an apply's answer that lands after is dropped, no reach confirm
  // opens or stays over another page, and no plan starts.
  const gone = useUnmountSignal();
  const helpId = useId();
  // Once the latest plan failed, the controls show the request of the plan in the table again,
  // which Apply sends; `controls` keeps the failed request for its fault and Retry.
  const reverted = planError !== null && shown !== null && controls !== shown;
  const form = reverted ? shown : controls;
  // The changes a plan makes with the table's choices, which Apply and its reach confirm count.
  const changes = (p: OntologyPlan) => p.rows.filter((r) => writes(r, choices)).length;
  // The status line's sentence for a plan: its counts, or that the file changes nothing. The
  // counts end with a period, so a screen reader reads a sentence after them on its own.
  const planSentence = (p: OntologyPlan) =>
    reviewable(p) ? `${planSummary(p)}.` : docsText("ui.structure.review.nothing", { namespace: where });

  // `retried`: a busy plan goes once more after the server's wait.
  const replan = async (c: Controls, retried = false): Promise<void> => {
    // A file whose read ends after the dialog went is not planned.
    if (gone.current?.aborted) return;
    latestPlan.current?.abort();
    const asked = new AbortController();
    latestPlan.current = asked;
    const latest = () => !asked.signal.aborted;
    setControls(c);
    setPlanning(true);
    setPlanError(null);
    setPickError(null);
    setStatus(docsText("ui.structure.review.checking", { file: c.file.name }));
    try {
      // A later plan or the dialog's close cancels this request; the bound still ends it.
      const answer = await planOntology(scope, planRequest(c), { signal: withRequestBound(asked.signal) });
      if (!latest()) return;
      const retiring = c.prune ? answer.rows.filter((row) => row.action === "retire") : [];
      if (retiring.length > agreed.current) {
        const yes = await pruneAgreed(c, answer, retiring, asked.signal);
        if (!latest()) return;
        // A no unticks Prune: the same controls plan again without it.
        if (!yes) return replan({ ...c, prune: false });
      }
      agreed.current = retiring.length;
      // Choices stay for the terms the new plan still lists: one now same or kept is there
      // again when a Mode change brings the change back.
      setChoices((ch) => new Map([...ch].filter(([key]) => answer.rows.some((row) => termKey(row) === key))));
      setPlan(answer);
      setShown(c);
      setStatus("");
    } catch (err) {
      if (!latest()) return;
      const s = fileBusySeconds(err);
      if (s !== null && !retried) {
        setStatus(docsText("ui.structure.review.file_busy_retrying", { namespace: where, s: fmtInt(s) }));
        await wait(s * 1000);
        // A change made during the wait asked for a later plan, which replaces this one.
        if (latest()) return replan(c, true);
        return;
      }
      setStatus("");
      setPlanError(err);
    } finally {
      // A plan this one started (after a no to Prune, or a busy retry) is the latest now and
      // ends the wait itself.
      if (latest()) setPlanning(false);
    }
  };

  // Shows a plan that retires more terms than the person agreed to under its Retire rows, then
  // asks with their count and first names, which a screen reader hears; Apply waits for the
  // answer (`planning`). `stop`: the plan's signal, aborted as a later plan is asked or the
  // dialog goes, which closes the confirm unanswered.
  const pruneAgreed = async (
    c: Controls,
    answer: OntologyPlan,
    retiring: PlanRow[],
    stop: AbortSignal,
  ): Promise<boolean> => {
    setAsking({ plan: answer, made: c });
    setStatus("");
    const base = docsText(c.base ? "ui.structure.review.prune_base" : "ui.structure.review.prune_no_base");
    const yes = await confirmAction({
      title: docsCount("ui.structure.review.prune_title", retiring.length),
      message: `${retiresWords(retiring)} ${base}`,
      confirmLabel: docsText("ui.structure.review.prune_confirm"),
      danger: true,
      signal: stop,
    });
    // A yes shows this plan; a no puts back the one the table showed. A later plan closes this
    // confirm as it is asked, before it can set a question of its own.
    setAsking(null);
    return yes;
  };

  // Plans the controls on screen with `over` changed.
  const replanWith = (over: Partial<Controls>) => {
    if (form) void replan({ ...form, ...over });
  };

  // The summary takes the focus once a plan is shown.
  useEffect(() => {
    if (plan) summary.current?.focus();
  }, [plan]);

  const pick = async (picked: File | undefined, which: "file" | "base") => {
    if (!picked) return;
    if (picked.size > PLAN_MAX_BYTES) {
      const size = mibUp(picked.size);
      const key = which === "base" ? "ui.structure.review.base_too_large" : "ui.structure.review.too_large";
      setPickError(docsText(key, { file: picked.name, size, limit: PLAN_LIMIT_MIB }));
      return;
    }
    if (which === "base" && form && formatOf(picked.name) !== form.file.format) {
      const words = { file: picked.name, format: formatOf(picked.name).toUpperCase() };
      setPickError(docsText("ui.structure.review.base_format", { ...words, expected: form.file.format.toUpperCase() }));
      return;
    }
    setStatus(docsText("ui.structure.review.reading"));
    const text = await picked.text();
    const next = { name: picked.name, text, format: formatOf(picked.name) };
    if (which === "base") return replanWith({ base: next });
    // A new file's table shows nothing until its plan answers. The server reads the base in
    // the file's format: a file in the other one drops it.
    const kept = form?.base?.format === next.format ? form.base : null;
    setPlan(null);
    setShown(null);
    await replan({ ...(form ?? FIRST), file: next, base: kept });
  };

  const removeBase = () => {
    replanWith({ base: null });
    // The Remove button leaves with the earlier version: the picker in its place takes the focus.
    baseButton.current?.focus();
  };

  const apply = async (skipRefused: boolean) => {
    if (!shown || !plan) return;
    const r: PlanRequest = {
      ...planRequest(shown),
      ...chosen(plan, choices),
      onRefusal: skipRefused ? "skip" : "stop",
    };
    setBusy(true);
    // Until the apply is sent, only the reach plan has run: its failure applied nothing, and
    // a Cancel in its confirm leaves the status line and the last failure as they were.
    let sent = false;
    try {
      // An org apply writes every namespace that follows the org: confirm its reach first.
      // It sends the table's `expect`, so a term moved since the table showed it is refused.
      const reach = isOrgScope(scope)
        ? await confirmApplyReach("file", scope, r, changes, gone.current, setChecking)
        : "confirmed";
      if (gone.current?.aborted) return;
      if (reach !== "confirmed") {
        setBusy(false);
        // What Apply sends changes no term now: Loom has changed them since this plan. Plan
        // again, so the table shows them as Loom holds them.
        if (reach === "unchanged") void replan(shown);
        return;
      }
      sent = true;
      setApplyError(null);
      setChangedSince(null);
      const answer = await applyRetried(scope, r, plan.expect);
      if (gone.current?.aborted) return;
      onApplied(appliedWords(answer, where));
      onClose();
    } catch (err) {
      if (gone.current?.aborted) return;
      setBusy(false);
      const rows = refusedRows(err);
      if (rows?.length) {
        // The rows the apply refused take their place in the table, so the footer counts
        // them: a moved term or one refused now is chosen again, every other keeps its choice.
        const named = new Set(rows.map(termKey));
        const now = withRefusedRows(plan, rows);
        const moved = rows.filter((row) => row.cause === "changed_since_preview");
        setChoices((c) => new Map([...c].filter(([key]) => !named.has(key))));
        setPlan(now);
        setChangedSince({ plan: now, n: moved.length });
        setFilter(null);
        if (moved.length > 0) focusFirstRow(moved);
        return;
      }
      setApplyError({ err, reach: !sent });
      primary.current?.focus();
    }
  };

  // The plan in the table and the request it answered: while a prune count is asked, that plan.
  const { plan: table, made } = asking ?? { plan, made: shown };
  const { conflicts, refused } = table ? blockers(table, choices, false) : { conflicts: [], refused: [] };
  const sending = table ? changes(table) : 0;
  const after = table ? typesAfter(table, choices) : null;
  const fault = documentFault(planError);
  // The document of the plan that failed, which holds the fault.
  const faulty = fault?.inBase ? controls?.base : controls?.file;
  const busyFor = fileBusySeconds(applyError?.err);
  // Cancel, Close and Escape wait for the apply, not for the reach read before it: that read
  // writes nothing, and closing the dialog aborts it (`gone`).
  const holdOpen = busy && !checking;
  const applyHeld = busy || planning;

  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      closeDisabled={holdOpen}
      title={docsText("ui.structure.review.title")}
      className="w-full max-w-[960px]"
    >
      <div className="space-y-4">
        <div className="space-y-1">
          <Button
            type="secondary"
            htmlType="button"
            iconLeft="upload"
            disabled={busy}
            onClick={() => fileInput.current?.click()}
            aria-describedby={helpId}
          >
            {form ? form.file.name : docsText("ui.structure.review.upload")}
          </Button>
          <input
            ref={fileInput}
            type="file"
            accept=".yaml,.yml,.json,application/json,application/yaml,text/yaml"
            className="hidden"
            aria-label={docsText("ui.structure.review.upload")}
            onChange={(e) => {
              const picked = e.target.files?.[0];
              e.target.value = "";
              void pick(picked, "file");
            }}
          />
          <p id={helpId} className="m-0 text-xs text-text-muted">
            {docsText("ui.structure.review.upload_help")}
          </p>
        </div>
        {form && (
          <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Button
                ref={baseButton}
                type="secondary"
                htmlType="button"
                disabled={busy}
                onClick={() => baseInput.current?.click()}
              >
                {form.base
                  ? docsText("ui.structure.review.base_picked", { file: form.base.name })
                  : docsText("ui.structure.review.base_label")}
              </Button>
              {form.base && (
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={docsText("ui.structure.review.base_remove_named", { file: form.base.name })}
                  disabled={busy}
                  onClick={removeBase}
                >
                  {docsText("ui.structure.review.base_remove")}
                </Button>
              )}
              <input
                ref={baseInput}
                type="file"
                accept={ACCEPT[form.file.format]}
                className="hidden"
                aria-label={docsText("ui.structure.review.base_label")}
                onChange={(e) => {
                  const picked = e.target.files?.[0];
                  e.target.value = "";
                  void pick(picked, "base");
                }}
              />
            </div>
            <ChoiceGroup
              inline
              label={docsText("ui.structure.review.mode")}
              value={form.mode}
              // create_only never retires a term: the server refuses prune with it.
              onChange={(m) => replanWith(m === "create_only" ? { mode: m, prune: false } : { mode: m })}
              options={MODES}
              disabled={busy}
            />
            <Checkbox
              label={docsText("ui.structure.review.prune")}
              checked={form.prune}
              disabled={busy || form.mode === "create_only"}
              onCheckedChange={(c) => replanWith({ prune: c === true })}
            />
          </div>
        )}
        <p ref={summary} tabIndex={-1} role="status" className="m-0 text-sm">
          {checking ? docsText("ui.structure.review.reach_checking") : status || (table && planSentence(table))}
          {reverted && ` ${docsText("ui.structure.review.plan_kept")}`}
          {changedSince?.plan === table &&
            changedSince.n > 0 &&
            ` ${docsCount("ui.structure.review.changed_since", changedSince.n)}`}
        </p>
        {pickError !== null && <Alert role="alert" state="danger" text={pickError} />}
        {planError !== null &&
          (fault ? (
            <div className="space-y-2">
              <Alert role="alert" state="danger" text={fault.text} />
              {faulty && fault.line > 0 && <SourceView text={faulty.text} line={fault.line} label={faulty.name} />}
            </div>
          ) : isOpAbsent(planError) ? (
            <Alert role="alert" state="warning" text={docsText("ui.structure.files_unsupported")} />
          ) : fileBusySeconds(planError) !== null ? (
            <Alert
              role="alert"
              state="warning"
              text={docsText("ui.structure.review.file_busy", {
                namespace: where,
                s: fmtInt(fileBusySeconds(planError) ?? 1),
              })}
            />
          ) : (
            <div className="space-y-2">
              <Alert
                role="alert"
                state="danger"
                title={docsText("ui.structure.review.plan_failed")}
                text={errorLine(planError, { read: true })}
              />
              {controls && (
                <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void replan(controls)}>
                  {docsText("ui.structure.review.retry")}
                </Button>
              )}
            </div>
          ))}
        {table?.scope_mismatch && (
          <div className="space-y-1">
            <Alert role="status" state="warning" text={table.scope_mismatch} />
            {form?.prune && (
              <Checkbox
                label={docsText("ui.structure.review.retarget", { namespace: where })}
                checked={form.retarget}
                disabled={busy}
                onCheckedChange={(c) => replanWith({ retarget: c === true })}
              />
            )}
          </div>
        )}
        {table?.first_types && addsType(table, choices) && (
          <Alert role="status" state="info" text={table.first_types} />
        )}
        {table && after !== null && (
          <Alert
            role="status"
            state="warning"
            text={docsText("ui.structure.review.types_warning", {
              namespace: where,
              n: fmtInt(after),
              offered: fmtInt(table.offered_per_input ?? 0),
            })}
          />
        )}
        {table && reviewable(table) && (
          <ReviewTable
            plan={table}
            base={Boolean(made?.base)}
            choices={choices}
            onChoices={setChoices}
            // While Prune's count is asked, the table lists the Retire rows it counts.
            filter={asking ? "retire" : filter}
            onFilter={setFilter}
            disabled={busy}
          />
        )}
        {applyError !== null && (
          <Alert
            role="alert"
            state="danger"
            title={docsText(applyError.reach ? "ui.structure.review.reach_failed" : "ui.structure.review.apply_failed")}
            text={
              busyFor !== null
                ? docsText("ui.structure.review.file_busy", { namespace: where, s: fmtInt(busyFor) })
                : leaseBusy(applyError.err)
                  ? docsText("ui.structure.review.lease_busy", { namespace: where })
                  : isOpAbsent(applyError.err)
                    ? docsText("ui.structure.files_unsupported")
                    : errorLine(applyError.err, { read: applyError.reach })
            }
          />
        )}
      </div>
      <ModalFooter>
        {conflicts.length > 0 && (
          <Button type="secondary" htmlType="button" onClick={() => showRows(setFilter, "conflict", conflicts)}>
            {docsCount("ui.structure.review.conflicts_open", conflicts.length)}
          </Button>
        )}
        {refused.length > 0 && (
          <Button type="secondary" htmlType="button" onClick={() => showRows(setFilter, "refused", refused)}>
            {docsCount("ui.structure.review.refused_open", refused.length)}
          </Button>
        )}
        {/* With no other row to write, skipping the refused terms would apply nothing. */}
        {refused.length > 0 && conflicts.length === 0 && sending > 0 && !applyReason && (
          <BusyButton type="secondary" htmlType="button" busy={applyHeld} onClick={() => void apply(true)}>
            {docsText("ui.structure.review.skip_refused")}
          </BusyButton>
        )}
        <Button type="secondary" htmlType="button" disabled={holdOpen} onClick={onClose}>
          {docsText("ui.dialog.cancel")}
        </Button>
        {table && sending > 0 && (
          <Unavailable reason={applyReason}>
            <BusyButton
              ref={primary}
              type="primary"
              htmlType="button"
              busy={applyHeld}
              aria-disabled={conflicts.length > 0 || refused.length > 0 || undefined}
              onClick={() => {
                if (conflicts.length === 0 && refused.length === 0) void apply(false);
              }}
            >
              {docsCount("ui.structure.review.apply", sending)}
            </BusyButton>
          </Unavailable>
        )}
      </ModalFooter>
    </Modal>
  );
}
