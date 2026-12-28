import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  isOrgScope,
  listStarters,
  type OntologyApplied,
  type OntologyEntry,
  type OntologyPlan,
  type OntologyStarter,
  type PlanAction,
  type PlanRequest,
  type PlanRow,
  planOntology,
  scopeWords,
  starterOf,
} from "../../api/structure";
import { Alert, ChoiceGroup, type ChoiceOption, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { termKey } from "../../flows/TermDialog";
import { docsCount, docsText } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useUnmountSignal } from "../../lib/hooks";
import { refusedField } from "../../lib/notApplied";
import { applyRetried, fileBusySeconds, leaseBusy, refusedRows } from "../../lib/ontologyRefusals";
import { isOpAbsent } from "../../lib/opAbsent";
import { wait } from "../../lib/wait";
import { confirmApplyReach } from "./ReachConfirm";
import {
  ReviewTable,
  addsType,
  type Choices,
  planSummary,
  reviewable,
  showRows,
  ticked,
  typesAfter,
  withRefusedRows,
} from "./ReviewTable";

type Status = NonNullable<PlanRequest["status"]>;
const STATUSES: ChoiceOption<Status>[] = [
  { value: "accepted", label: docsText("ui.structure.starter.accepted") },
  { value: "pending", label: docsText("ui.structure.starter.pending") },
];
// A starter plans create-only: no conflict to choose for.
const NO_CHOICES: Choices = new Map();

const label = (s: OntologyStarter) => `${s.name}@${s.version}`;

/** Whether a server without starters refused a plan or an apply with `starter`: the op is
 *  absent, or a server a release behind ignores `starter` and refuses the call for the
 *  `document` it requires, with nothing written. The list, the plan and the apply may each
 *  reach a server of another build during an upgrade. */
const noStarters = (err: unknown) => isOpAbsent(err) || refusedField(err, ["document"]) !== null;

/** The version of each starter the listed terms record as their source, the highest
 *  `@v` among `starter:<name>@<v>`. */
function appliedVersions(entries: readonly OntologyEntry[]): Map<string, number> {
  const applied = new Map<string, number>();
  for (const e of entries) {
    const starter = starterOf(e.source);
    if (starter === null) continue;
    const [name, version] = starter.split("@");
    applied.set(name, Math.max(applied.get(name) ?? 0, Number(version) || 0));
  }
  return applied;
}

/** Whether a create-only plan keeps the listed term: the namespace stores a row of it, or
 *  it is an org term the namespace inherits, which the list serves only while the org holds
 *  it (a seed relation the org sets is still written). */
const keeps = (e: OntologyEntry) => e.sha256 !== "absent" || e.origin === "org";

/** "engineering@2 is available: 3 new terms" for each starter whose latest version is newer
 *  than the one the listed terms record and adds terms the namespace neither stores a row of
 *  nor inherits from its org: what its create-only plan adds, a `follow: seed` entry over a
 *  listed seed relation included. */
export function newerLines(starters: readonly OntologyStarter[], entries: readonly OntologyEntry[]): string[] {
  const applied = appliedVersions(entries);
  const held = new Set(entries.filter(keeps).map(termKey));
  return starters.flatMap((s) => {
    if (s.version !== s.latest || (applied.get(s.name) ?? s.latest) >= s.latest) return [];
    const n = s.terms.filter((t) => !held.has(termKey(t))).length;
    return n > 0 ? [docsCount("ui.structure.starter.newer", n, { starter: label(s) })] : [];
  });
}

/** How many terms a plan adds: the count Add and its reach confirm name. */
const adds = (plan: OntologyPlan) => plan.rows.filter((r) => r.action === "add").length;

/** Whether a row adds one of the starter's own terms: a seed relation it puts in use moves
 *  to `layer: follow`, and Pending writes it accepted. */
const addsOwnTerm = (r: PlanRow) =>
  r.action === "add" && !r.fields?.some((f) => f.field === "layer" && f.result === "follow");

/** The sentence the status line takes after an apply of a starter: under Pending, how many
 *  of the terms written wait for an accept. */
function addedWords(answer: OntologyApplied, starter: string, status: Status, where: string): string {
  const { written } = answer.applied;
  if (written === 0) return docsText("ui.structure.starter.nothing", { namespace: where, starter });
  const pending = status === "pending" ? answer.rows.filter(addsOwnTerm).length : 0;
  if (pending === 0) return docsCount("ui.structure.starter.added", written, { starter });
  if (pending === written) return docsCount("ui.structure.starter.added_pending", written, { starter });
  return docsCount("ui.structure.starter.added_some_pending", pending, { starter, written: fmtInt(written) });
}

/**
 * Add starter vocabulary, from the toolbar's More menu or the first-run block: the starter
 * vocabularies Loom ships (`namespace.list_ontology_starters`), the latest version of each,
 * one picked and planned against the namespace (`namespace.plan_ontology` with `starter`),
 * and the review table with a checkbox per term to add. A refused term starts unticked and
 * locked, so it never holds Add back, and "1 refused: show it" ("{n} refused: show them")
 * applies the Refused chip and focuses the first refused row; Add applies the ticked terms
 * (`only`) with the plan's `expect`, and a term the apply refuses comes back in the table
 * as refused, unticked and locked, for the next Add to leave out. "Add as" Accepted or
 * Pending plans again, since a pending term changes nothing until it is accepted, and the
 * table and Add are hidden until that plan answers. A pick and Add as leave the focus on
 * their radio, and only the answer to the latest plan is shown. A plan refused as busy goes
 * once more after the server's wait. Above the picker, a starter whose newer version adds
 * terms the namespace neither stores nor inherits from its org says so, from the listed
 * terms' sources, with no call. At the org scope Add first confirms where the ticked terms
 * reach, or, when they add nothing now, plans again with the table and Add hidden until it
 * answers; sent terms hold the dialog open until Add answers.
 * A viewer previews: Add is unavailable with the apply op's role reason.
 */
export function StarterDialog({
  scope,
  entries,
  applyReason,
  onApplied,
  onClose,
}: {
  scope: { org: string; namespace: string };
  /** The namespace's listed terms: their sources tell which starter version it applied. */
  entries: readonly OntologyEntry[];
  /** The role reason Add is unavailable with; null for an admin. */
  applyReason: string | null;
  onApplied: (said: string) => void;
  onClose: () => void;
}) {
  const where = scopeWords(scope);
  const [starters, setStarters] = useState<OntologyStarter[] | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const [picked, setPicked] = useState<OntologyStarter | null>(null);
  const [addAs, setAddAs] = useState<Status>("accepted");
  const [plan, setPlan] = useState<OntologyPlan | null>(null);
  const [off, setOff] = useState<ReadonlySet<string>>(() => new Set());
  const [filter, setFilter] = useState<PlanAction | null>(null);
  const [status, setStatus] = useState("");
  const [planError, setPlanError] = useState<unknown>(null);
  // `reach`: the failure is the org Add's reach plan, a read, so nothing was added.
  const [applyError, setApplyError] = useState<{ err: unknown; reach: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  // While the org Add's reach is read. The status line says so: a screen reader hears the
  // dialog's status region, not the app's, which the modal hides.
  const [checking, setChecking] = useState(false);
  const summary = useRef<HTMLParagraphElement>(null);
  // The number of the latest plan asked for: an answer to an earlier one is dropped, so the
  // table and Add always follow the starter and the Add as picked last.
  const latestPlan = useRef(0);
  // Aborted as the dialog goes: an answer that lands after is dropped, and a reach confirm
  // never opens over another page.
  const gone = useUnmountSignal();
  const focusSummary = useRef(false);

  // Move focus as the new plan appears. A later frame can take it back from Add or a radio.
  useLayoutEffect(() => {
    if (plan && focusSummary.current) {
      focusSummary.current = false;
      summary.current?.focus();
    }
  }, [plan]);

  const load = async () => {
    setListError(null);
    setStarters(null);
    try {
      const listed = await listStarters(scope.org);
      if (!gone.current?.aborted) setStarters(listed);
    } catch (err) {
      if (!gone.current?.aborted) setListError(err);
    }
  };
  // Read once, when the dialog opens.
  useEffect(() => {
    void load();
  }, []);

  // `focus`: after a Retry, whose button the plan removes, the summary takes the focus once
  // the plan is shown. A pick or Add as keeps it on its radio, where an arrow key checks
  // the next option; the summary, a status region, says the plan. `retried`: a busy plan
  // goes once more after the wait the server names, as Apply file's does.
  const replan = async (starter: OntologyStarter, as: Status, focus: boolean, retried = false) => {
    const asked = ++latestPlan.current;
    setPlanError(null);
    setApplyError(null);
    setStatus(docsText("ui.structure.starter.checking", { starter: label(starter) }));
    try {
      const answer = await planOntology(scope, { starter: label(starter), status: as });
      if (gone.current?.aborted || asked !== latestPlan.current) return;
      // Terms unticked stay unticked while the plan lists them; a refused one is never ticked.
      setOff((o) => new Set([...o].filter((key) => answer.rows.some((r) => termKey(r) === key))));
      focusSummary.current = focus;
      setPlan(answer);
      setStatus(
        reviewable(answer)
          ? planSummary(answer)
          : docsText("ui.structure.starter.nothing", { namespace: where, starter: label(starter) }),
      );
    } catch (err) {
      if (gone.current?.aborted || asked !== latestPlan.current) return;
      const s = fileBusySeconds(err);
      if (s !== null && !retried) {
        setStatus(docsText("ui.structure.starter.busy_retrying", { namespace: where, s: fmtInt(s) }));
        await wait(s * 1000);
        // A pick or Add as during the wait asked for a newer plan, which replaces this one.
        if (!gone.current?.aborted && asked === latestPlan.current) await replan(starter, as, focus, true);
        return;
      }
      setStatus("");
      setPlanError(err);
    }
  };

  const apply = async () => {
    if (!picked || !plan) return;
    const only = ticked(plan, off)
      .rows.filter((r) => r.action === "add")
      .map(({ kind, name }) => ({ kind, name }));
    const request = { starter: label(picked), status: addAs, only };
    setBusy(true);
    // Until the apply is sent, only the reach plan has run: its failure added nothing, and a
    // Cancel in its confirm leaves the last failure shown.
    let sent = false;
    try {
      // An org Add writes every namespace that follows the org: confirm its reach first.
      const reach = isOrgScope(scope)
        ? await confirmApplyReach("starter", scope, request, adds, gone.current, setChecking)
        : "confirmed";
      if (gone.current?.aborted) return;
      if (reach !== "confirmed") {
        setBusy(false);
        // The ticked terms add nothing now: Loom has held them since this plan. Plan again, so
        // the table shows them as Loom holds them. As for Add as, the table and Add go until
        // that plan answers, so no Add is sent over the plan it replaces; the summary then takes
        // the focus Add had.
        if (reach === "unchanged") {
          setPlan(null);
          void replan(picked, addAs, true);
        }
        return;
      }
      sent = true;
      setApplyError(null);
      const answer = await applyRetried(scope, request, plan.expect);
      if (gone.current?.aborted) return;
      onApplied(addedWords(answer, label(picked), addAs, where));
      onClose();
    } catch (err) {
      if (gone.current?.aborted) return;
      setBusy(false);
      const rows = refusedRows(err);
      if (rows?.length) {
        // A term refused now, such as one whose alias another term took since the preview,
        // takes its row's place. Create-only keeps a term Loom added since (`kept`), so no
        // row comes back changed since the preview. The summary says the new counts, as
        // Add may be gone with nothing left to add.
        const now = withRefusedRows(plan, rows);
        focusSummary.current = true;
        setPlan(now);
        setStatus(planSummary(now));
        setFilter(null);
        return;
      }
      setApplyError({ err, reach: !sent });
    }
  };

  const latest = starters?.filter((s) => s.version === s.latest) ?? [];
  const options: ChoiceOption<string>[] = latest.map((s) => ({
    value: s.name,
    label: docsText("ui.structure.starter.option", {
      title: s.title,
      summary: s.summary.charAt(0).toLowerCase() + s.summary.slice(1),
      n: fmtInt(s.terms.length),
    }),
  }));
  const writing = plan ? ticked(plan, off) : null;
  const refused = plan ? plan.rows.filter((r) => r.action === "refused") : [];
  const sending = writing ? adds(writing) : 0;
  const after = writing ? typesAfter(writing, NO_CHOICES) : null;
  const failure = (err: unknown, read: boolean) => {
    const s = fileBusySeconds(err);
    if (s !== null) return docsText("ui.structure.starter.busy", { namespace: where, s: fmtInt(s) });
    if (leaseBusy(err)) return docsText("ui.structure.review.lease_busy", { namespace: where });
    // Any failure, a lost connection included: on a read the line never says a write may have landed.
    return errorLine(err, { read });
  };
  // Cancel, Close and Escape wait for the apply, not for the reach read before it: that read
  // writes nothing, and closing the dialog aborts it (`gone`).
  const holdOpen = busy && !checking;
  const unsupported = <Alert role="alert" state="warning" text={docsText("ui.structure.starters_unsupported")} />;

  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      closeDisabled={holdOpen}
      title={docsText("ui.structure.starter.title")}
      className="w-full max-w-[960px]"
    >
      <div className="space-y-4">
        {starters === null && listError === null && (
          <p role="status" className="m-0 text-sm text-text-muted">
            {docsText("ui.structure.starter.loading")}
          </p>
        )}
        {listError !== null &&
          (isOpAbsent(listError) ? (
            unsupported
          ) : (
            <div className="space-y-2">
              <Alert role="alert" state="danger" text={docsText("ui.structure.starter.load_failed")} />
              <Button type="secondary" htmlType="button" onClick={() => void load()}>
                {docsText("ui.structure.review.retry")}
              </Button>
            </div>
          ))}
        {starters !== null &&
          newerLines(starters, entries).map((line) => (
            <p key={line} className="m-0 text-sm">
              {line}
            </p>
          ))}
        {starters !== null && (
          <div className="flex flex-wrap items-start gap-x-6 gap-y-3">
            <ChoiceGroup
              label={docsText("ui.structure.starter.pick")}
              value={picked?.name ?? ""}
              onChange={(name) => {
                const next = latest.find((s) => s.name === name) ?? null;
                setPicked(next);
                setPlan(null);
                setOff(new Set());
                setFilter(null);
                if (next) void replan(next, addAs, false);
              }}
              options={options}
              disabled={busy}
            />
            {picked && (
              <ChoiceGroup
                label={docsText("ui.structure.starter.add_as")}
                value={addAs}
                onChange={(as) => {
                  setAddAs(as);
                  // The shown plan's rows read the other status: Add would write what they
                  // do not say. The ticks stay for the terms the new plan lists.
                  setPlan(null);
                  void replan(picked, as, false);
                }}
                options={STATUSES}
                disabled={busy}
              />
            )}
          </div>
        )}
        <p ref={summary} tabIndex={-1} role="status" className="m-0 text-sm">
          {checking ? docsText("ui.structure.starter.reach_checking") : status}
        </p>
        {planError !== null &&
          (noStarters(planError) ? (
            unsupported
          ) : (
            <div className="space-y-2">
              <Alert
                role="alert"
                state="danger"
                title={docsText("ui.structure.starter.plan_failed")}
                text={failure(planError, true)}
              />
              {picked && (
                <Button type="secondary" htmlType="button" onClick={() => void replan(picked, addAs, true)}>
                  {docsText("ui.structure.review.retry")}
                </Button>
              )}
            </div>
          ))}
        {writing?.first_types && addsType(writing, NO_CHOICES) && (
          <Alert role="status" state="info" text={writing.first_types} />
        )}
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
            base={false}
            choices={NO_CHOICES}
            onChoices={() => {}}
            filter={filter}
            onFilter={setFilter}
            ticks={{ off, onChange: setOff }}
            disabled={busy}
          />
        )}
        {applyError !== null &&
          (noStarters(applyError.err) ? (
            unsupported
          ) : (
            <Alert
              role="alert"
              state="danger"
              title={docsText(
                applyError.reach ? "ui.structure.starter.reach_failed" : "ui.structure.starter.apply_failed",
              )}
              text={failure(applyError.err, applyError.reach)}
            />
          ))}
      </div>
      <ModalFooter>
        {refused.length > 0 && (
          <Button type="secondary" htmlType="button" onClick={() => showRows(setFilter, "refused", refused)}>
            {docsCount("ui.structure.review.refused_open", refused.length)}
          </Button>
        )}
        <Button type="secondary" htmlType="button" disabled={holdOpen} onClick={onClose}>
          {docsText("ui.dialog.cancel")}
        </Button>
        {plan && sending > 0 && (
          <Unavailable reason={applyReason}>
            <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void apply()}>
              {docsCount("ui.structure.starter.apply", sending)}
            </BusyButton>
          </Unavailable>
        )}
      </ModalFooter>
    </Modal>
  );
}
