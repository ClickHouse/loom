import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import {
  isOrgScope,
  type OntologyFileFormat,
  type OntologyPlan,
  type PlanAction,
  type PlanRequest,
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
import { fmtInt } from "../../lib/format";
import { useMounted, useUnmountSignal } from "../../lib/hooks";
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

const formatOf = (name: string): OntologyFileFormat => (name.toLowerCase().endsWith(".json") ? "json" : "yaml");
/** The files a picker offers: the earlier version is read in the file's format. */
const ACCEPT: Record<OntologyFileFormat, string> = {
  yaml: ".yaml,.yml,application/yaml,text/yaml",
  json: ".json,application/json",
};

/** A refusal of a document itself: its line, when it has one, and which document it is
 *  in, the file or the earlier version (`base`). */
function documentFault(err: unknown): { text: string; line: number; inBase: boolean } | null {
  if (!(err instanceof ApiError) || err.detail.reason !== "document_invalid") return null;
  return { text: err.serverMessage, line: Number(err.detail.line) || 0, inBase: err.detail.document === "base" };
}

/**
 * Apply file, from the toolbar's More menu or the first-run block: a loom-ontology/1 file
 * planned against the namespace (`namespace.plan_ontology`) and shown in the review table,
 * then applied with the plan's `expect` (`namespace.apply_ontology`), so it writes exactly
 * what the table shows. Mode, Prune, a base and Apply to this namespace anyway re-plan; a
 * resolution, Keep Loom's and Skip refused are sent with Apply. A viewer previews: Apply is
 * unavailable with the apply op's role reason. No `source` is sent: a file record is for a
 * file a repository keeps, which the CI workflow applies. A busy server is tried once more
 * after its wait while planning; an apply that meets another save's claim on the
 * vocabulary is sent once more after 1 s. An apply refused for terms changed since the
 * preview, or refused now, shows those terms as the server planned them now, to be chosen
 * again or skipped, and the next apply expects them as Loom holds them now. A plan with no
 * row to review says the file changes nothing. The earlier version is read in the
 * file's format: a file picked in the other format drops it, and Remove plans without it.
 * A document fault shows the faulty line in the document that holds it. With Prune ticked,
 * every plan that retires more terms than the one before asks with the count, and a no
 * unticks Prune. While a plan runs, Apply and Skip refused are busy, so a press always
 * sends the plan the table shows. At the org scope Apply, busy meanwhile, plans what it
 * sends, the status line saying so, and first confirms with where that reaches; a failed
 * plan of that reach says nothing was applied, and closing the dialog meanwhile aborts it.
 * While an apply runs, every control that changes what it sends is disabled; once it is
 * sent, Cancel and Close are too and Escape does nothing until it answers, so the page
 * always says it.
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
  const [file, setFile] = useState<Picked | null>(null);
  const [base, setBase] = useState<Picked | null>(null);
  const [mode, setMode] = useState<Mode>("create_update");
  const [prune, setPrune] = useState(false);
  const [retarget, setRetarget] = useState(false);
  const [plan, setPlan] = useState<OntologyPlan | null>(null);
  const [choices, setChoices] = useState<Choices>(() => new Map());
  const [filter, setFilter] = useState<PlanAction | null>(null);
  const [status, setStatus] = useState("");
  const [planError, setPlanError] = useState<unknown>(null);
  // `reach`: the failure is the org apply's reach plan, a read, so nothing was applied.
  const [applyError, setApplyError] = useState<{ err: unknown; reach: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  // While the org apply's reach is read. The status line says so: a screen reader hears the
  // dialog's status region, not the app's, which the modal hides.
  const [checking, setChecking] = useState(false);
  // How many plans run. Each may replace the table, so Apply and Skip refused wait for them:
  // a press meanwhile would send the new request with the old table's `expect` and count.
  const [planning, setPlanning] = useState(0);
  const [changedSince, setChangedSince] = useState(0);
  // The retire count of the plan shown with Prune ticked, which the person agreed to.
  const agreed = useRef(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const baseInput = useRef<HTMLInputElement>(null);
  const baseButton = useRef<HTMLButtonElement>(null);
  const summary = useRef<HTMLParagraphElement>(null);
  const primary = useRef<HTMLButtonElement>(null);
  const mounted = useMounted();
  // Aborted as the dialog goes, so no reach or prune confirm opens or stays over another page.
  const gone = useUnmountSignal();
  const helpId = useId();
  const request = (over: Partial<PlanRequest> = {}): PlanRequest | null =>
    file && {
      document: file.text,
      format: file.format,
      base: base?.text,
      mode,
      prune,
      retarget,
      ...over,
    };

  // `name`: the file's, which a plan of a file just picked has before its state does.
  const replan = async (
    r: PlanRequest | null,
    name = file?.name ?? "",
    retried = false,
  ): Promise<OntologyPlan | null> => {
    if (!r) return null;
    // Counted until `finally`. A re-plan started from here (after a no to Prune, or a busy
    // retry) counts itself first, so the count never drops to 0 in between.
    setPlanning((n) => n + 1);
    // A plan without Prune leaves nothing agreed, even when it fails: ticking Prune again asks.
    if (!r.prune) agreed.current = 0;
    setPlanError(null);
    // The moved terms' sentence describes the plan this one replaces.
    setChangedSince(0);
    setStatus(docsText("ui.structure.review.checking", { file: name }));
    try {
      const answer = await planOntology(scope, r);
      if (!mounted.current) return null;
      // Choices stay for the terms the new plan still lists: one now same or kept is there
      // again when a Mode change brings the change back.
      setChoices((c) => new Map([...c].filter(([key]) => answer.rows.some((row) => termKey(row) === key))));
      setPlan(answer);
      setStatus(
        reviewable(answer) ? planSummary(answer) : docsText("ui.structure.review.nothing", { namespace: where }),
      );
      if (await pruneAgreed(r, answer)) return answer;
      if (!mounted.current) return null;
      // A no to the terms Prune retires unticks it.
      setPrune(false);
      return replan({ ...r, prune: false }, name);
    } catch (err) {
      if (!mounted.current) return null;
      const s = fileBusySeconds(err);
      if (s !== null && !retried) {
        setStatus(docsText("ui.structure.review.file_busy_retrying", { namespace: where, s: fmtInt(s) }));
        await wait(s * 1000);
        return replan(r, name, true);
      }
      setStatus("");
      setPlanError(err);
      return null;
    } finally {
      setPlanning((n) => n - 1);
    }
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
      setPlanError(new Error(docsText(key, { file: picked.name, size, limit: PLAN_LIMIT_MIB })));
      return;
    }
    if (which === "base" && file && formatOf(picked.name) !== file.format) {
      const words = { file: picked.name, format: formatOf(picked.name).toUpperCase() };
      setPlanError(
        new Error(docsText("ui.structure.review.base_format", { ...words, expected: file.format.toUpperCase() })),
      );
      return;
    }
    setStatus(docsText("ui.structure.review.reading"));
    const text = await picked.text();
    const next = { name: picked.name, text, format: formatOf(picked.name) };
    if (which === "base") {
      setBase(next);
      await replan(request({ base: text }));
      return;
    }
    // The server reads the base in the file's format: a file in the other one drops it.
    const kept = base?.format === next.format ? base : null;
    setFile(next);
    setBase(kept);
    setPlan(null);
    await replan({ document: text, format: next.format, base: kept?.text, mode, prune, retarget }, next.name);
  };

  // Whether the person agrees to the terms `answer`, planned from `r`, retires. With Prune
  // ticked, a plan that retires more than the plan before asks with the count, so a file or
  // an earlier version picked after the confirm never retires terms unasked.
  const pruneAgreed = async (r: PlanRequest, answer: OntologyPlan): Promise<boolean> => {
    const retiring = r.prune ? answer.rows.filter((row) => row.action === "retire").length : 0;
    const before = agreed.current;
    agreed.current = retiring;
    if (retiring <= before) return true;
    return confirmAction({
      title: docsCount("ui.structure.review.prune_title", retiring),
      message: docsText(r.base === undefined ? "ui.structure.review.prune_no_base" : "ui.structure.review.prune_base"),
      confirmLabel: docsText("ui.structure.review.prune_confirm"),
      danger: true,
      signal: gone.current,
    });
  };

  const togglePrune = (on: boolean) => {
    setPrune(on);
    void replan(request({ prune: on }));
  };

  const removeBase = () => {
    setBase(null);
    // The Remove button leaves with the earlier version: the picker in its place takes the focus.
    baseButton.current?.focus();
    void replan(request({ base: undefined }));
  };

  const apply = async (skipRefused: boolean) => {
    const r = request({ ...chosenFields(), onRefusal: skipRefused ? "skip" : "stop" });
    if (!r || !plan) return;
    setBusy(true);
    setApplyError(null);
    setChangedSince(0);
    // Until the apply is sent, only the reach plan has run: its failure applied nothing.
    let sent = false;
    try {
      // An org apply writes in every namespace that follows the org: nothing is sent before
      // the admin saw where the rows it writes reach. It still sends the table's `expect`, so
      // a term moved since the table's plan is refused, never written unseen. Cancel returns
      // the focus to the button that asked, which stays focusable while busy.
      const ok = !isOrgScope(scope) || (await confirmApplyReach("file", sending, scope, r, gone.current, setChecking));
      if (!mounted.current) return;
      if (!ok) return setBusy(false);
      sent = true;
      const answer = await applyRetried(scope, r, plan.expect);
      if (!mounted.current) return;
      onApplied(appliedWords(answer, where));
      onClose();
    } catch (err) {
      if (!mounted.current) return;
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
        setStatus(planSummary(now));
        setChangedSince(moved.length);
        setFilter(null);
        if (moved.length > 0) focusFirstRow(moved);
        return;
      }
      setApplyError({ err, reach: !sent });
      primary.current?.focus();
    }
  };
  const chosenFields = () => (plan ? chosen(plan, choices) : {});

  const { conflicts, refused } = plan ? blockers(plan, choices, false) : { conflicts: [], refused: [] };
  const sending = plan ? plan.rows.filter((r) => writes(r, choices)).length : 0;
  const after = plan ? typesAfter(plan, choices) : null;
  const fault = documentFault(planError);
  const faulty = fault?.inBase ? base : file;
  const busyFor = fileBusySeconds(applyError?.err);
  // Cancel, Close and Escape wait for the apply, not for the reach read before it: that read
  // writes nothing, and closing the dialog aborts it (`gone`).
  const holdOpen = busy && !checking;
  const applyHeld = busy || planning > 0;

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
            {file ? file.name : docsText("ui.structure.review.upload")}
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
        {file && (
          <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Button
                ref={baseButton}
                type="secondary"
                htmlType="button"
                disabled={busy}
                onClick={() => baseInput.current?.click()}
              >
                {base
                  ? docsText("ui.structure.review.base_picked", { file: base.name })
                  : docsText("ui.structure.review.base_label")}
              </Button>
              {base && (
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={docsText("ui.structure.review.base_remove_named", { file: base.name })}
                  disabled={busy}
                  onClick={removeBase}
                >
                  {docsText("ui.structure.review.base_remove")}
                </Button>
              )}
              <input
                ref={baseInput}
                type="file"
                accept={ACCEPT[file.format]}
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
              value={mode}
              onChange={(m) => {
                setMode(m);
                // create_only never retires a term: the server refuses prune with it.
                if (m === "create_only") setPrune(false);
                void replan(request(m === "create_only" ? { mode: m, prune: false } : { mode: m }));
              }}
              options={MODES}
              disabled={busy}
            />
            <Checkbox
              label={docsText("ui.structure.review.prune")}
              checked={prune}
              disabled={busy || mode === "create_only"}
              onCheckedChange={(c) => togglePrune(c === true)}
            />
          </div>
        )}
        <p ref={summary} tabIndex={-1} role="status" className="m-0 text-sm">
          {checking ? docsText("ui.structure.review.reach_checking") : status}
          {changedSince > 0 && ` ${docsCount("ui.structure.review.changed_since", changedSince)}`}
        </p>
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
              {file && (
                <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void replan(request())}>
                  {docsText("ui.structure.review.retry")}
                </Button>
              )}
            </div>
          ))}
        {plan?.scope_mismatch && (
          <div className="space-y-1">
            <Alert role="status" state="warning" text={plan.scope_mismatch} />
            {prune && (
              <Checkbox
                label={docsText("ui.structure.review.retarget", { namespace: where })}
                checked={retarget}
                disabled={busy}
                onCheckedChange={(c) => {
                  setRetarget(c === true);
                  void replan(request({ retarget: c === true }));
                }}
              />
            )}
          </div>
        )}
        {plan?.first_types && addsType(plan, choices) && <Alert role="status" state="info" text={plan.first_types} />}
        {plan && after !== null && (
          <Alert
            role="status"
            state="warning"
            text={docsText("ui.structure.review.types_warning", {
              namespace: where,
              n: fmtInt(after),
              offered: fmtInt(plan.offered_per_input ?? 0),
            })}
          />
        )}
        {plan && reviewable(plan) && (
          <ReviewTable
            plan={plan}
            base={base !== null}
            choices={choices}
            onChoices={setChoices}
            filter={filter}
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
        {refused.length > 0 && conflicts.length === 0 && !applyReason && (
          <BusyButton type="secondary" htmlType="button" busy={applyHeld} onClick={() => void apply(true)}>
            {docsText("ui.structure.review.skip_refused")}
          </BusyButton>
        )}
        <Button type="secondary" htmlType="button" disabled={holdOpen} onClick={onClose}>
          {docsText("ui.dialog.cancel")}
        </Button>
        {plan && sending > 0 && (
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
