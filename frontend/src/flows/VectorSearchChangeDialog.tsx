import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  vectorSearchSet,
  vectorSetTarget,
  type VectorClassStatus,
  type VectorDryRun,
  type VectorGraphFallback,
  type VectorScopeStatus,
  type VectorSearchMethod,
  type VectorSearchSetAnswer,
} from "../api";
import { toast } from "../components/Toast";
import { Alert, ChoiceGroup, MetaList, MetaRow } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { errorRequestId } from "../lib/errors";
import { refusalLine } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { notApplied } from "../lib/notApplied";
import {
  FALLBACKS,
  FALLBACK_LABEL,
  METHODS,
  SHADOW_DEFAULT,
  classLabel,
  durationText,
  fallbackCostLine,
  followsUnbuilt,
  methodLabel,
  noBuildComing,
  percent,
  progressText,
  scopeLabel,
  servingText,
  size,
} from "../lib/vectorMethods";

/** What the dialog offers: a method, or the scope's default, which clears the override. */
type Choice = VectorSearchMethod | "default";

// What each method does, in view before a pick.
const DOES: Record<VectorSearchMethod, string> = {
  exact: "Compares the query with every vector at full precision.",
  codes_first: "Scans compressed codes of every vector, then ranks the best candidates at full precision.",
  hnsw: "Takes candidates from a graph index loaded in ClickHouse memory and ranks them at full precision.",
  ivf: "Reads the clusters nearest the query from a compressed copy and ranks the candidates at full precision.",
};

// What a graph scope's searches read while the graph cannot serve.
const FALLBACK_DOES: Record<VectorGraphFallback, string> = {
  copy: "Reads the compressed copy, through its nearest clusters once they are checked.",
  exact: "Compares the query with every vector at full precision.",
};

// What the dialog says in place of Confirm while a field it sent was not applied.
const NOT_TAKEN = "This server does not take a class or scope yet; nothing was changed.";
const FALLBACK_NOT_TAKEN = "This server does not take a fallback yet; nothing was changed.";

/** A figure in milliseconds, or "not measured" with none. */
const ms = (value: number | null | undefined) =>
  typeof value === "number" ? `${fmtInt(Math.round(value))} ms` : "not measured";

/** What the dry run says the change takes, a label and its value a row, what the
 *  `fallback` it names costs, then each warning with the setting it is weighed against. A
 *  change of the fallback alone (`builds` false) builds nothing: its cost line alone. */
function DryRunFigures({
  dry,
  builds,
  fallback,
}: {
  dry: VectorDryRun;
  builds: boolean;
  fallback: VectorGraphFallback | null;
}) {
  const cost = fallback && <p className="m-0 text-sm">{fallbackCostLine(fallback, dry.fallback_cost ?? null)}</p>;
  if (!builds) return cost;
  return (
    <>
      <MetaList>
        {dry.parts > 0 && (
          <>
            <MetaRow label="Partitions">{fmtInt(dry.partitions)}</MetaRow>
            <MetaRow label="Parts">
              {`${fmtInt(dry.parts)} parts; the index table will hold ${fmtInt(dry.table_parts)} of ${fmtInt(dry.part_budget)}`}
            </MetaRow>
          </>
        )}
        <MetaRow label="Memory">{size(dry.memory_bytes)} loaded</MetaRow>
        <MetaRow label="Storage">{size(dry.storage_bytes)}</MetaRow>
        <MetaRow label="Build time">{durationText(dry.build_seconds)}</MetaRow>
        <MetaRow label="Rebuild time">{durationText(dry.rebuild_seconds)}</MetaRow>
        <MetaRow label="Cold load">{durationText(dry.cold_load_seconds)}</MetaRow>
        {typeof dry.dead_row_rebuild_seconds === "number" && (
          <MetaRow label="Dead-row rebuild">about every {durationText(dry.dead_row_rebuild_seconds)}</MetaRow>
        )}
        <MetaRow label="Search p95">{ms(dry.p95_ms)}</MetaRow>
        <MetaRow label="CPU per search">{ms(dry.cpu_ms_per_search)}</MetaRow>
        {typeof dry.org_share === "number" && (
          <MetaRow label="Organization share">{percent(dry.org_share)}% of loaded memory</MetaRow>
        )}
        {typeof dry.deployment_share === "number" && (
          <MetaRow label="Deployment share">{percent(dry.deployment_share)}% of loaded memory</MetaRow>
        )}
        {typeof dry.clusters === "number" && <MetaRow label="Clusters">{fmtInt(dry.clusters)}</MetaRow>}
      </MetaList>
      {cost}
      {dry.warnings.map((w) => (
        <Alert
          key={w.code}
          state="warning"
          size="small"
          showIcon={false}
          text={w.setting ? `${w.text} (${w.setting})` : w.text}
        />
      ))}
    </>
  );
}

/** The choice that clears a scope's method. A derived shadow's default is the scan that
 *  ranks its rows, whatever the class default, which can be a graph no shadow takes; no
 *  status field names that scan while the scope holds a method of its own, so the choice
 *  names none. */
function defaultChoice(cls: VectorClassStatus, scope: string) {
  return scope === "derived"
    ? {
        value: "default" as const,
        label: SHADOW_DEFAULT,
        hint: "Clears this scope's method, so it takes the scan that ranks the shadow's rows.",
      }
    : {
        value: "default" as const,
        label: `Class default (${methodLabel(cls.default)})`,
        hint: "Clears this scope's method, so it follows the class default.",
      };
}

/** A failed call in the server's words, with its request id. */
function Failure({ error }: { error: unknown }) {
  const rid = errorRequestId(error);
  return (
    <Alert
      role="alert"
      state="danger"
      text={
        <>
          {refusalLine(error)}
          {rid && <span className="block font-mono text-xs">Request id: {rid}</span>}
        </>
      }
    />
  );
}

/** The latest dry run: of the change `key` names, out while it has neither an answer nor
 *  an error. */
type Dry = { key: string; answer?: VectorSearchSetAnswer; error?: unknown };

/**
 * The change of one scope's method. It opens on the first method the threshold watch
 * recommends that the server does not refuse now, else the one the scope holds, and offers
 * the scope's default (which clears its override) while the scope has one: the class
 * default, or for a derived shadow the scan that ranks its rows. A documents
 * scope picked for the graph index also chooses what its searches read while the graph
 * cannot serve (`fallback`). It sends a dry run only once the pick differs from what the
 * scope holds and is not refused, or at once for a failed build, which Retry build starts
 * again; a fallback of its own is sent beside the method, or alone while the method is the
 * one the scope holds, so a failed build is not begun again. Every new pick aborts the dry
 * run before it, so only the latest answer shows. Confirm sends the same change for real
 * once that dry run answered, with every field it sent applied; Cancel sends nothing.
 */
export function VectorSearchChangeDialog({
  id,
  cls,
  scope,
  onClose,
}: {
  id: { org: string; namespace: string };
  cls: VectorClassStatus;
  scope: VectorScopeStatus;
  onClose: (changed: boolean) => void;
}) {
  // The method the scope holds: none while it follows a default no build reads, so a pick
  // of that default's own method is the change that builds it.
  const current = followsUnbuilt(scope) ? null : scope.configured;
  // The sentence a method is refused with now; the method the scope holds stays offered.
  const refusal = (method: VectorSearchMethod) => (method !== current ? scope.refused?.[method] : undefined);
  // The watch recommends from its last pass, the refusals are of now: skip what they refuse.
  const [pick, setPick] = useState<Choice>(
    () => scope.threshold?.recommended.find((m) => !refusal(m)) ?? scope.configured,
  );
  // What the scope reads while its graph cannot serve; a scope whose status holds no
  // fallback, as any class but documents, is offered none.
  const [fallback, setFallback] = useState<VectorGraphFallback | null>(scope.fallback ?? null);
  const [dry, setDry] = useState<Dry | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // The live region's sentence: the dry run's answer as it lands, cleared while one is out.
  // A failure stays out of it: its alert announces it.
  const [said, setSaid] = useState("");
  // The fallback answers while a graph cannot serve, so only a pick of the graph index
  // chooses one, and only one other than the scope's is sent.
  const offersFallback = pick === "hnsw" && !!scope.fallback;
  const sentFallback = offersFallback && fallback !== scope.fallback ? fallback : null;
  const again = scope.phase === "failed" && pick === current && sentFallback === null;
  // A refused pick, which only an unbuilt default the dialog opens on can be, is not weighed:
  // its radio says why.
  const refused = pick !== "default" && !!refusal(pick);
  const changesMethod = pick === "default" ? scope.source !== "default" : !refused && (pick !== current || again);
  const method = changesMethod ? pick : null;
  const differs = method !== null || sentFallback !== null;
  const key = `${method ?? ""}/${sentFallback ?? ""}`;
  const target = vectorSetTarget(cls.vector_class, scope.scope);
  const options = { vectorClass: cls.vector_class, scope: scope.scope, fallback: sentFallback };

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setSaid("");
      if (!differs) {
        setDry(null);
        return;
      }
      setDry({ key });
      vectorSearchSet(id, method, { ...options, dryRun: true, signal })
        .then((answer) => {
          if (!live()) return;
          setDry({ key, answer });
          setSaid("Cost calculated");
        })
        .catch((e: unknown) => {
          if (live()) setDry({ key, error: e });
        });
    },
    [key],
  );

  const answer = dry?.key === key ? dry.answer : undefined;
  const calculating = !!dry && dry.key === key && !dry.answer && dry.error === undefined;
  // A server that ignored the class or the scope would set the documents whole namespace,
  // and one that ignored the fallback would set nothing it was asked to.
  const ignored = answer ? notApplied(answer, [...Object.keys(target), ...(sentFallback ? ["fallback"] : [])]) : [];
  const ready = differs && !!answer && ignored.length === 0 && !busy;

  const confirm = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      const done = await vectorSearchSet(id, method, options);
      // Another admin may have set the same method since the dry run: nothing was written.
      const what = method === null ? "Fallback set" : "Vector search method set";
      toast(done.changed ? what : "Already set; nothing changed", "ok");
      onClose(true);
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  const name = `${classLabel(cls.vector_class)}, ${scopeLabel(scope)}`;
  return (
    <Modal
      open
      layer="confirm"
      onOpenChange={(open) => !open && onClose(false)}
      title={`Change method: ${name}`}
      className="w-full max-w-[560px]"
    >
      <div className="space-y-3">
        <p className="m-0 text-sm text-text-muted">
          {`Now: ${methodLabel(scope.configured)}; ${servingText(scope)}`}
          {noBuildComing(scope) ? "." : `; ${progressText(scope)}.`}
        </p>
        <ChoiceGroup<Choice>
          label="Method"
          value={pick}
          onChange={setPick}
          options={[
            ...(scope.source !== "default" ? [defaultChoice(cls, scope.scope)] : []),
            ...METHODS.map((m) => ({
              value: m,
              label: methodLabel(m),
              hint: DOES[m],
              unavailable: refusal(m),
            })),
          ]}
        />
        {offersFallback && fallback && (
          <ChoiceGroup<VectorGraphFallback>
            label="When the graph cannot serve"
            value={fallback}
            onChange={setFallback}
            options={FALLBACKS.map((f) => ({
              value: f,
              label: FALLBACK_LABEL[f],
              hint: FALLBACK_DOES[f],
            }))}
          />
        )}
        <section aria-label="Dry run" aria-busy={calculating || undefined} className="space-y-2">
          {!differs ? (
            !refused && (
              <p className="m-0 text-sm text-text-muted">
                This is what the scope holds. Pick another method to see what the change takes.
              </p>
            )
          ) : calculating ? (
            <p className="m-0 text-sm text-text-muted">Calculating what the change takes…</p>
          ) : dry?.error !== undefined ? (
            <Failure error={dry.error} />
          ) : answer?.dry_run ? (
            <DryRunFigures dry={answer.dry_run} builds={method !== null} fallback={sentFallback} />
          ) : null}
          {ignored.length > 0 && (
            <Alert
              role="alert"
              state="danger"
              text={ignored.every((f) => f === "fallback") ? FALLBACK_NOT_TAKEN : NOT_TAKEN}
            />
          )}
        </section>
        {error !== null && <Failure error={error} />}
        <p role="status" aria-live="polite" className="sr-only">
          {said}
        </p>
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={() => onClose(false)}>
          Cancel
        </Button>
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          aria-disabled={!ready || undefined}
          onClick={() => void confirm()}
        >
          {calculating ? "Calculating cost…" : again ? "Retry build" : "Confirm"}
        </BusyButton>
      </ModalFooter>
    </Modal>
  );
}
