// Regression suites' Decision labelling tab: writers claim linked sets of sampled
// documents, label them and adjudicate disagreements (`DecisionLabelForm`); the
// measurement owner draws a sample, follows its progress, reads and recomputes its report
// and closes it. Labellers label blind: the tab calls no decision read. It reads the
// page's scope, the shared collection `suites_of` names, else the header's namespace.
import { useId, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import {
  type DecisionLabels,
  type DecisionSample,
  decisionLabel,
  decisionSample,
  type LabelItem,
  type LabelItemState,
} from "../../api/decisionStrata";
import { confirmAction } from "../../components/ConfirmDialog";
import { toastError } from "../../components/Toast";
import { fieldError, ListTime, SectionHeading, Unavailable } from "../../components/ui";
import { useScopeTitle } from "../../lib/collectionPlaces";
import { LABELLING_ABSENT, originName } from "../../lib/decisionStrataWords";
import { useStore } from "../../lib/state";
import { sampleQuery, type CollectionScope } from "../../lib/suitesPlace";
import {
  CloseTask,
  DrawButton,
  DrawSampleDialog,
  NO_SAMPLE,
  noSampleFor,
  SAMPLE_CLOSED,
  SampleProgress,
  strataGap,
  strataStale,
  taskMoved,
  useStrata,
  wholeIn,
} from "./DecisionSample";
import { confirmLeave, DecisionLabelForm } from "./DecisionLabelForm";
import { DecisionStrataReport } from "./DecisionStrataReport";

export const REVIEW_SAMPLED = "Review sampled decisions";
export const NONE_LEFT = "Nothing is left for you to label in this sample.";
export const SETS_RANGE = "A whole number from 1 to 10.";
export const REPORT = "Report";

/** Where a labelled item stands for its labeller, as a badge. */
const ITEM_STATES: Record<LabelItemState, { text: string; state: BadgeState }> = {
  claimed: { text: "To label", state: "neutral" },
  labelled: { text: "Labelled", state: "info" },
  agreed: { text: "Agreed", state: "success" },
  needs_adjudication: { text: "Needs adjudication", state: "warning" },
  adjudicated: { text: "Adjudicated", state: "success" },
  reviewed: { text: "Reviewed", state: "success" },
  drifted: { text: "Changed", state: "warning" },
};

/** The held items by set, in the order the server listed them. */
function bySet(items: LabelItem[]): LabelItem[][] {
  const sets = new Map<string, LabelItem[]>();
  for (const item of items) sets.set(item.set_id, [...(sets.get(item.set_id) ?? []), item]);
  return [...sets.values()];
}

/** The stored report, as `get` served it or `report` computed it (`computed`), with when;
 *  "No report yet." before the first. A computed report that counts items and decisions
 *  the admin's access admits and not every admin reads (per-item ones, and those that
 *  carry a label) says so: the stored one, which others read, leaves them out. So does a
 *  computed report that left items out because a copy's access could not be checked now;
 *  a `get` answer's count of those is the progress's (`SampleProgress`). */
function StoredReport({ sample, computed }: { sample: DecisionSample; computed: boolean }) {
  if (!sample.reported_at) return <p className="m-0 text-sm text-text-muted">No report yet.</p>;
  const added = sample.caller_counted;
  const unchecked = sample.caller_unchecked;
  return (
    <div className="space-y-3">
      <p className="m-0 text-sm text-text-muted">
        Reported <ListTime time={sample.reported_at} />
      </p>
      {added > 0 && (
        <p className="m-0 text-sm text-text-muted">
          {`These figures also count ${added.toLocaleString()} ${added === 1 ? "item or decision" : "items and decisions"} your access admits that not every admin reads. The stored report, which other admins and the alert read, leaves them out.`}
        </p>
      )}
      {computed && unchecked > 0 && (
        <p className="m-0 text-sm text-text-muted">
          {`${unchecked.toLocaleString()} ${unchecked === 1 ? "item is" : "items are"} left out because an access check could not be made now. Run the report again after the source syncs.`}
        </p>
      )}
      <DecisionStrataReport sample={sample} />
    </div>
  );
}

/** What the page knows of the open label form's draft: whether it holds unsaved edits,
 *  and the setter the form tells it with. */
export interface Unsaved {
  unsaved: boolean;
  onUnsaved: (unsaved: boolean) => void;
}

/** The writer's sets: **Take sets**, each held set with its documents and **Give back**,
 *  and the document open in the label form. Opening another document over unsaved edits
 *  asks first. */
function WriterLabelling({
  scope,
  labels,
  onChanged,
  unsaved,
  onUnsaved,
}: {
  scope: CollectionScope;
  labels: DecisionLabels;
  onChanged: () => void;
} & Unsaved) {
  const id = useId();
  const [count, setCount] = useState("1");
  // Set by Take: the field shows its error from then on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [noneLeft, setNoneLeft] = useState(false);
  // The document open in the form, with its set as it was listed: an item the list loses
  // (released, or no longer the caller's) keeps its form and draft until it is closed.
  const [open, setOpen] = useState<{ item: LabelItem; set: LabelItem[] } | null>(null);
  const sets = bySet(labels.items);
  const wanted = wholeIn(count, 1, 10);
  const label = async (item: LabelItem, set: LabelItem[]) => {
    if (unsaved && item.item_id !== open?.item.item_id && !(await confirmLeave())) return;
    setOpen({ item, set });
  };

  const take = async () => {
    setChecked(true);
    if (wanted === null) return;
    setBusy(true);
    try {
      const answer = await decisionLabel(scope, "claim", {
        itemKind: "labelling",
        count: wanted,
        taskId: labels.task_id,
      });
      setNoneLeft(answer.none_left);
    } catch (e) {
      toastError("Couldn't take sets", e);
    } finally {
      setBusy(false);
      onChanged();
    }
  };
  const giveBack = async (set: LabelItem[]) => {
    const ok = await confirmAction({
      title: "Give back this set?",
      message: "Your labels in it stop counting.",
      confirmLabel: "Give back",
      danger: true,
    });
    if (!ok) return;
    try {
      await decisionLabel(scope, "release", { itemId: set[0].item_id, taskId: labels.task_id });
      if (open && set.some((i) => i.item_id === open.item.item_id)) setOpen(null);
    } catch (e) {
      toastError("Couldn't give the set back", e);
    } finally {
      onChanged();
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-2">
        <NumberField
          id={`${id}n`}
          label="Sets"
          min={1}
          max={10}
          value={count}
          onChange={setCount}
          className="w-24"
          {...fieldError(`${id}n-error`, checked && wanted === null && SETS_RANGE)}
        />
        <Button type="primary" htmlType="button" disabled={busy} onClick={() => void take()}>
          Take sets
        </Button>
      </div>
      {noneLeft && (
        <p className="m-0 text-sm text-text-muted" role="status">
          {NONE_LEFT}
        </p>
      )}
      {sets.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">You hold no set to label.</p>
      ) : (
        <ul className="m-0 list-none space-y-3 p-0" aria-label="Your sets">
          {sets.map((set, k) => (
            <li key={set[0].set_id} className="space-y-2 rounded border border-border p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="m-0 text-sm font-semibold">{`Set ${k + 1}`}</h3>
                <Button type="secondary" htmlType="button" onClick={() => void giveBack(set)}>
                  Give back
                </Button>
              </div>
              <ul className="m-0 list-none space-y-1 p-0">
                {set.map((item) => {
                  const state = ITEM_STATES[item.state] ?? ITEM_STATES.claimed;
                  return (
                    <li key={item.item_id} className="flex flex-wrap items-center gap-2 text-sm">
                      <Badge size="sm" state="neutral" text={originName(item.origin)} />
                      <span className="font-mono [overflow-wrap:anywhere]">{item.source_uri}</span>
                      <Badge size="sm" state={state.state} text={state.text} />
                      <Button
                        type="empty"
                        htmlType="button"
                        aria-label={`Label ${item.source_uri}`}
                        onClick={() => void label(item, set)}
                      >
                        Label
                      </Button>
                    </li>
                  );
                })}
              </ul>
            </li>
          ))}
        </ul>
      )}
      {open && (
        <DecisionLabelForm
          key={open.item.item_id}
          scope={scope}
          taskId={labels.task_id}
          item={open.item}
          set={open.set}
          onChanged={onChanged}
          onGiveBack={() => void giveBack(open.set)}
          onClose={() => setOpen(null)}
          onDirty={onUnsaved}
        />
      )}
    </div>
  );
}

/** The Decision labelling tab on `scope`. `unsaved` and `onUnsaved` carry the open label
 *  form's draft state to the page, which asks before a tab switch drops it. */
export function DecisionLabelling({ scope, unsaved, onUnsaved }: { scope: CollectionScope } & Unsaved) {
  const title = useScopeTitle(scope);
  const navigate = useStore((s) => s.navigate);
  const [strata, reload] = useStrata(scope, "labelling");
  const [drawing, setDrawing] = useState(false);
  // The report `report` computed, with the read it replaces: shown until a newer read lands.
  const [reported, setReported] = useState<{ over: DecisionSample | null; sample: DecisionSample } | null>(null);
  const [reporting, setReporting] = useState(false);
  const gap = strataGap(strata, LABELLING_ABSENT, "the decision sample", reload);
  const { labels, adminShut } = strata;
  const computed = reported && reported.over === strata.sample ? reported.sample : null;
  const sample = computed ?? strata.sample;
  const admin = adminShut === null && sample !== null;
  const open = admin ? sample.state === "open" : labels?.task_state === "open";

  const report = async () => {
    if (!sample) return;
    setReporting(true);
    try {
      const over = strata.sample;
      setReported({ over, sample: await decisionSample(scope, "report", { taskId: sample.task_id }) });
    } catch (e) {
      toastError("Couldn't compute the report", e);
      if (taskMoved(e)) reload();
    } finally {
      setReporting(false);
    }
  };
  const reportButton = (shut: string | null) => (
    <Unavailable reason={shut}>
      <Button type="secondary" htmlType="button" loading={reporting} onClick={() => void report()}>
        {REPORT}
      </Button>
    </Unavailable>
  );

  return (
    <div className="space-y-6">
      {gap ?? (
        <>
          {strataStale(strata, "the decision sample", reload)}
          {admin ? (
            <section className="space-y-3" aria-label="Sample">
              {sample.state === "none" ? (
                <div className="flex flex-wrap items-center gap-2">
                  <p className="m-0 text-sm text-text-muted">{NO_SAMPLE}</p>
                  <DrawButton shut={null} onDraw={() => setDrawing(true)} />
                </div>
              ) : (
                <>
                  {sample.state === "open" ? (
                    <SampleProgress sample={sample} reported={computed !== null} />
                  ) : (
                    <div className="flex flex-wrap items-center gap-2">
                      <p className="m-0 text-sm text-text-muted">{SAMPLE_CLOSED}</p>
                      <DrawButton shut={null} onDraw={() => setDrawing(true)} />
                    </div>
                  )}
                  <SectionHeading label="Report" level={2} />
                  <StoredReport sample={sample} computed={computed !== null} />
                  {sample.state === "open" && (
                    <div className="flex flex-wrap gap-2">
                      {reportButton(null)}
                      <CloseTask scope={scope} taskId={sample.task_id} shut={null} onClosed={reload} />
                    </div>
                  )}
                </>
              )}
            </section>
          ) : (
            labels && (
              <div className="flex flex-wrap items-center gap-2">
                {open ? (
                  <>
                    {reportButton(adminShut)}
                    <CloseTask scope={scope} taskId={labels.task_id} shut={adminShut} onClosed={reload} />
                  </>
                ) : (
                  <>
                    <p className="m-0 text-sm text-text-muted">{noSampleFor(title)}</p>
                    <DrawButton shut={adminShut} onDraw={() => setDrawing(true)} />
                  </>
                )}
              </div>
            )
          )}
          {open && labels && (
            <section className="space-y-3" aria-label="Your sets">
              <SectionHeading label="Your sets" level={2} />
              <WriterLabelling
                scope={scope}
                labels={labels}
                onChanged={reload}
                unsaved={unsaved}
                onUnsaved={onUnsaved}
              />
              <Button
                type="secondary"
                htmlType="button"
                onClick={() =>
                  navigate("admin:review_queue", {
                    query: sampleQuery(scope.collection, { tab: "meetings_chat", decisions_mode: "sample" }),
                  })
                }
              >
                {REVIEW_SAMPLED}
              </Button>
            </section>
          )}
        </>
      )}
      {drawing && (
        <DrawSampleDialog
          scope={scope}
          onClose={(drawn) => {
            setDrawing(false);
            if (drawn) reload();
          }}
        />
      )}
    </div>
  );
}
