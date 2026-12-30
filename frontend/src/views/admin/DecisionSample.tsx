// The Review queue's Decisions tab in Sample mode, and what Regression suites'
// Decision labelling shares with it: the reads both make of one measurement task
// (`useStrata`), the dialog that draws a task, each origin's progress and Close task. Both
// read the task's namespace by one rule: the shared collection their own address key
// names (`sample_of` here, `suites_of` there), else the header's namespace. On a
// collection the dashboard knows no role, so both reads go out and the server decides; on
// the picked namespace a known role gates each control.
import { type ReactNode, useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Switch } from "@clickhouse/click-ui/Switch";
import { Table } from "@clickhouse/click-ui/Table";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  type DecisionLabels,
  type DecisionSample,
  decisionLabel,
  decisionSample,
  inOriginOrder,
  type ItemKind,
  type LabelItem,
  type SampleRule,
  STRATUM_ORIGINS,
  type StratumOrigin,
} from "../../api/decisionStrata";
import { confirmAction } from "../../components/ConfirmDialog";
import { DateRange, type DayRange, dayBound } from "../../components/DateRange";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { Alert, described, fieldError, Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { parseChTime } from "../../lib/chTime";
import { useScopeTitle } from "../../lib/collectionPlaces";
import { ORIGIN_NAMES, originName, SAMPLES_ABSENT } from "../../lib/decisionStrataWords";
import { errorLine } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { needsRole } from "../../lib/namespaceRole";
import { isOpAbsent } from "../../lib/opAbsent";
import { useStore } from "../../lib/state";
import { type CollectionScope, suitesQuery, useSampleScope, useSuitesReason } from "../../lib/suitesPlace";

export const NO_SAMPLE = "No sample is open.";
/** What a writer reads while no sample is open: who opens one. */
export const noSampleFor = (place: string) => `${NO_SAMPLE} An admin of ${place} draws one.`;
export const SAMPLE_CLOSED = "The latest sample is closed.";
export const TASK_OPEN = "A sample is already open.";
export const DRAW = "Draw a sample";
export const CLOSE = "Close task";
export const LABEL_DOCUMENTS = "Label documents";

/** What one surface read of the task: the admin's `get`, the writer's `list`, and how
 *  they ended. */
export interface Strata {
  /** Not read yet, by a role allowed at least one of the two reads. */
  loading: boolean;
  sample: DecisionSample | null;
  labels: DecisionLabels | null;
  /** The server serves neither op: the surface says so once and offers nothing. */
  absent: boolean;
  /** A failed first read, which the surface shows in place of the task. */
  error: unknown;
  /** A failed re-read: the answers before it stay on screen, with this failure above them. */
  stale: unknown;
  /** Why the admin's controls are unavailable: the role the picked namespace gives, or a
   *  refused `get` on a collection; null for an admin. */
  adminShut: string | null;
  /** Why the writer's part reads nothing: the role the picked namespace gives. */
  writerShut: string | null;
}

interface Read {
  /** The place and roles it was read for: a read for another is not shown. */
  key: string;
  sample: DecisionSample | null;
  labels: DecisionLabels | null;
  refused: boolean;
  absent: boolean;
  error: unknown;
  stale: unknown;
}

/** The task's two reads, each made once and only by a role not known to be refused it:
 *  the admin's `get` (the task, its progress and its stored report) and the writer's
 *  `list` of `kind`. A refused `get` shows the writer's part, with the admin's controls
 *  unavailable for the admin role. `reload`, and each change of `again`, reads both again,
 *  and the answers held stay on screen until the new ones land, or when the read fails, so
 *  an open label form keeps its draft. */
export function useStrata(scope: CollectionScope, kind: ItemKind, again = 0): [Strata, () => void] {
  const whoami = useStore((s) => s.whoami);
  const title = useScopeTitle(scope);
  const adminReason = useSuitesReason("knowledge.suites.decision_sample", scope);
  const writerReason = useSuitesReason("knowledge.suites.decision_label", scope);
  const [reload, setReload] = useState(0);
  const [held, setRead] = useState<Read | null>(null);
  const key = JSON.stringify([scope.org, scope.namespace, kind, adminReason, writerReason]);
  const read = held?.key === key ? held : null;
  useAbortableEffect(
    async (signal, live) => {
      if (adminReason !== null && writerReason !== null) return;
      const [got, listed] = await Promise.allSettled([
        adminReason === null ? decisionSample(scope, "get", { signal }) : Promise.resolve(null),
        writerReason === null ? decisionLabel(scope, "list", { itemKind: kind, signal }) : Promise.resolve(null),
      ]);
      if (!live()) return;
      const refused = got.status === "rejected" && got.reason instanceof ApiError && got.reason.status === 403;
      const failures = [got, listed].flatMap((r, i) =>
        r.status === "rejected" && !(i === 0 && refused) ? [r.reason as unknown] : [],
      );
      const failure = failures[0] ?? null;
      setRead((held) =>
        held?.key === key && held.error === null && failure !== null
          ? { ...held, stale: failure }
          : {
              key,
              sample: got.status === "fulfilled" ? got.value : null,
              labels: listed.status === "fulfilled" ? listed.value : null,
              refused,
              absent: failures.some(isOpAbsent),
              error: failure,
              stale: null,
            },
      );
    },
    [key, reload, again],
  );
  const adminShut = adminReason ?? (read?.refused ? needsRole("admin", title, whoami) : null);
  return [
    {
      loading: read === null && (adminReason === null || writerReason === null),
      sample: read?.sample ?? null,
      labels: read?.labels ?? null,
      absent: read?.absent ?? false,
      error: read?.error ?? null,
      stale: read?.stale ?? null,
      adminShut,
      writerShut: writerReason,
    },
    () => setReload((n) => n + 1),
  ];
}

/** A write's refusal that changed the task under the page (a draw beside an open one, a
 *  closed task): the page reads it again. */
export const taskMoved = (e: unknown): boolean =>
  e instanceof ApiError && (e.detail.reason === "task_open" || e.detail.reason === "task_closed");

/** **Close task**, which asks first, then closes the task and reads the page again. */
export function CloseTask({
  scope,
  taskId,
  shut,
  onClosed,
}: {
  scope: CollectionScope;
  taskId: string;
  shut: string | null;
  onClosed: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const close = async () => {
    const ok = await confirmAction({
      title: "Close this sample?",
      message: "Labellers can no longer claim or label; its report stays readable.",
      confirmLabel: CLOSE,
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      await decisionSample(scope, "close", { taskId });
      toast("Sample closed.");
      onClosed();
    } catch (e) {
      toastError("Couldn't close the sample", e);
      if (taskMoved(e)) onClosed();
    } finally {
      setBusy(false);
    }
  };
  return (
    <Unavailable reason={shut}>
      <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void close()}>
        {CLOSE}
      </Button>
    </Unavailable>
  );
}

/** **Draw a sample**, which opens `DrawSampleDialog`. */
export function DrawButton({ shut, onDraw }: { shut: string | null; onDraw: () => void }) {
  return (
    <Unavailable reason={shut}>
      <Button type="primary" htmlType="button" onClick={onDraw}>
        {DRAW}
      </Button>
    </Unavailable>
  );
}

/** How many items an answer left out because a copy's access could not be checked now
 *  (`caller_unchecked`), and `again`, what to do once the source syncs; nothing for none. */
export function UncheckedNote({ count, again }: { count: number; again: string }) {
  if (count <= 0) return null;
  return (
    <p className="m-0 text-sm text-text-muted">
      {`${count.toLocaleString()} ${count === 1 ? "item is" : "items are"} left out because an access check could not be made now. ${again} after the source syncs.`}
    </p>
  );
}

/** Each drawn origin's progress, in the order the origins are listed, and how many reviews
 *  a `get` answer's progress left unread because a copy's access could not be checked now.
 *  `reported`: `sample` is a report's answer, whose report section says so instead. */
export function SampleProgress({ sample, reported = false }: { sample: DecisionSample; reported?: boolean }) {
  return (
    <>
      <Table
        aria-label="Progress by origin"
        size="sm"
        headers={[
          { label: "Origin" },
          { label: "Decisions drawn" },
          { label: "Decisions reviewed" },
          { label: "Documents drawn" },
          { label: "Labelled twice" },
          { label: "Adjudicated" },
        ]}
        rows={inOriginOrder(Object.keys(sample.origins)).map((origin) => {
          const p = sample.origins[origin];
          const n = (v: number) => ({ label: <span className="tabular">{fmtInt(v)}</span> });
          return {
            id: origin,
            items: [
              { label: originName(origin) },
              n(p.precision_drawn),
              n(p.precision_reviewed),
              n(p.documents_drawn + p.linked_drawn),
              n(p.labelled_twice),
              n(p.adjudicated),
            ],
          };
        })}
      />
      {!reported && <UncheckedNote count={sample.caller_unchecked} again="Read the task again" />}
    </>
  );
}

/** A whole number in [min, max] from a field's text, else null. */
export function wholeIn(text: string, min: number, max: number): number | null {
  const n = Number(text);
  return text.trim() !== "" && Number.isInteger(n) && n >= min && n <= max ? n : null;
}

/** The largest seed the server takes, 2^53 - 1: a JS number holds every seed exactly. */
const SEED_MAX = Number.MAX_SAFE_INTEGER;

const DAY_MS = 86_400_000;
/** The widest window the server draws from, in days, and the one an empty From takes. */
const WINDOW_DAYS_MAX = 366;
const WINDOW_DAYS_DEFAULT = 90;

/** What is wrong with a window from `since` to `until`, the instants the draw sends ("" for
 *  the server's default: `now` in place of `until`, the 90 days before it in place of
 *  `since`); null when the server takes it. */
function windowProblem(since: string, until: string, now: number): string | null {
  const end = parseChTime(until)?.getTime() ?? now;
  const start = parseChTime(since)?.getTime() ?? end - WINDOW_DAYS_DEFAULT * DAY_MS;
  if (start >= end) return "The window ends before it starts.";
  return end - start > WINDOW_DAYS_MAX * DAY_MS ? `The window spans at most ${WINDOW_DAYS_MAX} days.` : null;
}

/** The dialog that draws a task. It starts at the server's defaults: all five origins,
 *  100 decisions and 30 documents per origin, the last 90 days, linked sets, every source
 *  that mines decisions or is mirrored, and no seed. After the draw it shows the rule as
 *  the server states it. */
export function DrawSampleDialog({
  scope,
  onClose,
}: {
  scope: CollectionScope;
  /** The dialog closed: `drawn` when a task was drawn, or another one found open. */
  onClose: (drawn: boolean) => void;
}) {
  const id = useId();
  const [origins, setOrigins] = useState<Set<StratumOrigin>>(() => new Set(STRATUM_ORIGINS));
  const [precision, setPrecision] = useState("100");
  const [documents, setDocuments] = useState("30");
  const [days, setDays] = useState<DayRange>({ from: "", to: "" });
  const [linked, setLinked] = useState(true);
  const [sources, setSources] = useState("");
  const [seed, setSeed] = useState("");
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [drawn, setDrawn] = useState<DecisionSample | null>(null);
  const [refusal, setRefusal] = useState<string | null>(null);
  const [moved, setMoved] = useState(false);

  const perDecisions = wholeIn(precision, 0, 500);
  const perDocuments = wholeIn(documents, 0, 200);
  const seedValue = seed.trim() === "" ? null : wholeIn(seed, 0, SEED_MAX);
  // A picked day is the person's own day, from its start to its end, as the Documents page
  // bounds one; the window check runs on the instants sent.
  const since = dayBound(days.from);
  const until = dayBound(days.to, true);
  const errors = {
    origins: origins.size === 0 ? "Pick at least one origin." : null,
    precision: perDecisions === null ? "A whole number from 0 to 500." : null,
    documents: perDocuments === null ? "A whole number from 0 to 200." : null,
    seed: seed.trim() !== "" && seedValue === null ? `A whole number from 0 to ${SEED_MAX}.` : null,
    window: windowProblem(since, until, Date.now()),
  };
  const valid = Object.values(errors).every((e) => e === null);

  const draw = async () => {
    setChecked(true);
    if (!valid || perDecisions === null || perDocuments === null) return;
    const rule: Partial<SampleRule> = {
      origins: STRATUM_ORIGINS.filter((o) => origins.has(o)),
      precision_per_origin: perDecisions,
      documents_per_origin: perDocuments,
      linked,
      sources: sources
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean),
      ...(since ? { since } : {}),
      ...(until ? { until } : {}),
      ...(seedValue === null ? {} : { seed: seedValue }),
    };
    setBusy(true);
    setRefusal(null);
    try {
      setDrawn(await decisionSample(scope, "draw", { rule }));
    } catch (e) {
      if (e instanceof ApiError && e.detail.reason === "task_open") {
        setRefusal(TASK_OPEN);
        setMoved(true);
      } else toastError("Couldn't draw the sample", e);
    } finally {
      setBusy(false);
    }
  };

  const done = () => onClose(drawn !== null || moved);
  return (
    <Modal open onOpenChange={(open) => !open && done()} title={DRAW} className="w-full max-w-[560px]">
      {drawn ? (
        <div className="space-y-4">
          <p className="m-0 text-sm">The sample is drawn by this rule:</p>
          <p className="m-0 text-sm text-text-muted">{drawn.rule_text}</p>
          <ModalFooter>
            <Button type="primary" htmlType="button" onClick={done}>
              Done
            </Button>
          </ModalFooter>
        </div>
      ) : (
        <form
          noValidate
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            void draw();
          }}
        >
          <fieldset
            className="m-0 min-w-0 border-0 p-0"
            aria-describedby={checked && errors.origins ? `${id}o` : undefined}
          >
            <legend className="mb-2 p-0 text-sm font-semibold">Origins</legend>
            <div className="flex flex-wrap gap-x-4 gap-y-2">
              {STRATUM_ORIGINS.map((o) => (
                <Checkbox
                  key={o}
                  label={ORIGIN_NAMES[o]}
                  checked={origins.has(o)}
                  onCheckedChange={(on) =>
                    setOrigins((was) => {
                      const next = new Set(was);
                      if (on === true) next.add(o);
                      else next.delete(o);
                      return next;
                    })
                  }
                />
              ))}
            </div>
            {checked && errors.origins && (
              <p id={`${id}o`} className="m-0 mt-1 text-xs text-danger">
                {errors.origins}
              </p>
            )}
          </fieldset>
          <div className="grid gap-3 sm:grid-cols-2">
            <NumberField
              id={`${id}p`}
              label="Decisions per origin"
              min={0}
              max={500}
              value={precision}
              onChange={setPrecision}
              {...fieldError(`${id}p-error`, checked && errors.precision)}
            />
            <NumberField
              id={`${id}d`}
              label="Documents per origin"
              min={0}
              max={200}
              value={documents}
              onChange={setDocuments}
              {...fieldError(`${id}d-error`, checked && errors.documents)}
            />
          </div>
          <DateRange
            label="Window"
            legend
            value={days}
            onChange={setDays}
            hint={`Empty: the last ${WINDOW_DAYS_DEFAULT} days. At most ${WINDOW_DAYS_MAX} days.`}
            error={checked ? errors.window : null}
          />
          <Switch
            label="Draw linked documents with each sampled document"
            checked={linked}
            onCheckedChange={(on) => setLinked(on === true)}
          />
          <div>
            <TextField
              id={`${id}s`}
              label="Sources (optional)"
              value={sources}
              onChange={setSources}
              aria-describedby={`${id}s-hint`}
            />
            <p id={`${id}s-hint`} className="m-0 mt-1 text-xs text-text-muted">
              Source names, separated by commas. Empty: every source that mines decisions or is mirrored.
            </p>
          </div>
          <div>
            <TextField
              id={`${id}e`}
              label="Seed (optional)"
              value={seed}
              onChange={setSeed}
              {...described(`${id}e-hint`, fieldError(`${id}e-error`, checked && errors.seed))}
            />
            <p id={`${id}e-hint`} className="m-0 mt-1 text-xs text-text-muted">
              Set the seed of an earlier sample to draw it again.
            </p>
          </div>
          {refusal && <Alert role="alert" state="warning" text={refusal} />}
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={done} disabled={busy}>
              Cancel
            </Button>
            <Button type="primary" htmlType="submit" loading={busy}>
              Draw
            </Button>
          </ModalFooter>
        </form>
      )}
    </Modal>
  );
}

/** What a surface shows in place of the task while it cannot show it: the role that reads
 *  nothing, the read in flight, a server without the ops, or a failed read. Null once the
 *  task is read. */
export function strataGap(strata: Strata, absent: string, things: string, retry: () => void): ReactNode {
  if (strata.writerShut !== null && strata.adminShut !== null)
    return <p className="m-0 text-sm text-text-muted">{strata.writerShut}</p>;
  if (strata.loading) return <TableSkeleton label={`Loading ${things}`} />;
  if (strata.absent) return <p className="m-0 text-sm text-text-muted">{absent}</p>;
  if (strata.error !== null) return <ListState kind="error" things={things} error={strata.error} onRetry={retry} />;
  return null;
}

/** What a surface shows above the task it holds while a re-read of it failed, with
 *  **Retry**; null otherwise. */
export function strataStale(strata: Strata, things: string, retry: () => void): ReactNode {
  if (strata.stale === null) return null;
  return (
    <p className="m-0 flex flex-wrap items-center gap-2 text-sm text-text-muted" role="status">
      {`Couldn't refresh ${things}: ${errorLine(strata.stale, { read: true })}`}
      <Button type="empty" htmlType="button" onClick={retry}>
        Retry
      </Button>
    </p>
  );
}

/** The writer's claimed decisions in Sample mode: **Take 5 decisions**, then each claimed
 *  decision opened with its review actions (`render`), **Reviewed** once a person's review
 *  stands on it, and **Give back**. */
function WriterSample({
  scope,
  labels,
  render,
  onChanged,
}: {
  scope: CollectionScope;
  labels: DecisionLabels;
  render: (item: LabelItem, onReviewed: () => void) => ReactNode;
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [noneLeft, setNoneLeft] = useState(false);
  const act = async (what: string, run: () => Promise<void>) => {
    setBusy(true);
    try {
      await run();
    } catch (e) {
      toastError(what, e);
    } finally {
      setBusy(false);
      onChanged();
    }
  };
  const take = () =>
    act("Couldn't take decisions", async () => {
      const answer = await decisionLabel(scope, "claim", { itemKind: "precision", count: 5, taskId: labels.task_id });
      setNoneLeft(answer.none_left);
    });
  const giveBack = (item: LabelItem) =>
    act("Couldn't give the decision back", async () => {
      await decisionLabel(scope, "release", { itemId: item.item_id, taskId: labels.task_id });
    });
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <Button type="primary" htmlType="button" disabled={busy} onClick={() => void take()}>
          Take 5 decisions
        </Button>
      </div>
      {noneLeft && (
        <p className="m-0 text-sm text-text-muted" role="status">
          No decision is left for you to review in this sample.
        </p>
      )}
      {labels.items.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">You hold no sampled decision.</p>
      ) : (
        <ul className="m-0 list-none space-y-3 p-0" aria-label="Your sampled decisions">
          {labels.items.map((item) => (
            <li key={item.item_id} className="rounded border border-border p-3">
              <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
                <Badge size="sm" state="neutral" text={originName(item.origin)} />
                <span className="font-mono [overflow-wrap:anywhere]">{item.memory_key}</span>
                {item.state === "reviewed" && <Badge size="sm" state="success" text="Reviewed" />}
              </div>
              {item.state !== "reviewed" && (
                <>
                  {render(item, onChanged)}
                  <Button
                    type="secondary"
                    htmlType="button"
                    className="mt-2"
                    disabled={busy}
                    onClick={() => void giveBack(item)}
                  >
                    Give back
                  </Button>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Sample mode of the Decisions tab: the measurement owner draws a sample and
 *  follows its progress, and writers take sampled decisions and review them with the tab's
 *  own review actions (`render`: the tab's row read on its scope, or the memory drawer). It
 *  reads the scope `sample_of` names, else the header's namespace, and sends that namespace
 *  on every call. */
export function DecisionSampleMode({
  render,
}: {
  render: (item: LabelItem, scope: CollectionScope, onReviewed: () => void) => ReactNode;
}) {
  const scope = useSampleScope();
  const title = useScopeTitle(scope);
  const navigate = useStore((s) => s.navigate);
  // A decision reviewed in the memory drawer writes there, which reads the sample again.
  const drawerWrites = useStore((s) => s.memoriesVersion);
  const [strata, reload] = useStrata(scope, "precision", drawerWrites);
  const [drawing, setDrawing] = useState(false);
  const gap = strataGap(strata, SAMPLES_ABSENT, "the decision sample", reload);
  const { sample, labels, adminShut } = strata;
  const admin = adminShut === null && sample !== null;
  const open = admin ? sample.state === "open" : labels?.task_state === "open";
  return (
    <div className="space-y-4">
      {scope.collection !== null && <Alert role="status" state="info" text={`Decision sample of ${title}.`} />}
      {gap ?? (
        <>
          {strataStale(strata, "the decision sample", reload)}
          {admin ? (
            sample.state === "open" ? (
              <section aria-label="Progress" className="space-y-3">
                <SampleProgress sample={sample} />
                <CloseTask scope={scope} taskId={sample.task_id} shut={null} onClosed={reload} />
              </section>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <p className="m-0 text-sm text-text-muted">{sample.state === "closed" ? SAMPLE_CLOSED : NO_SAMPLE}</p>
                <DrawButton shut={null} onDraw={() => setDrawing(true)} />
              </div>
            )
          ) : (
            labels && (
              <div className="flex flex-wrap items-center gap-2">
                {open ? (
                  <CloseTask scope={scope} taskId={labels.task_id} shut={adminShut} onClosed={reload} />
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
            <section aria-label="Your part" className="space-y-3">
              <WriterSample
                scope={scope}
                labels={labels}
                render={(item, onReviewed) => render(item, scope, onReviewed)}
                onChanged={reload}
              />
              <Button
                type="secondary"
                htmlType="button"
                onClick={() =>
                  navigate("admin:suites", {
                    query: suitesQuery(scope.collection, { suites_tab: "decision_labelling" }),
                  })
                }
              >
                {LABEL_DOCUMENTS}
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
