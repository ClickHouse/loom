import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  vectorSearchSet,
  vectorSetTarget,
  type VectorClassStatus,
  type VectorDryRun,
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
  CLASS_LABEL,
  METHODS,
  METHOD_LABEL,
  durationText,
  followsUnbuilt,
  percent,
  progressText,
  scopeLabel,
  servingText,
  size,
} from "../lib/vectorMethods";

/** What the dialog offers: a method, or the class default, which clears the override. */
type Choice = VectorSearchMethod | "default";

// What each method does, in view before a pick.
const DOES: Record<VectorSearchMethod, string> = {
  exact: "Compares the query with every vector at full precision.",
  codes_first: "Scans compressed codes of every vector, then ranks the best candidates at full precision.",
  hnsw: "Takes candidates from a graph index loaded in ClickHouse memory and ranks them at full precision.",
  ivf: "Reads the clusters nearest the query from a compressed copy and ranks the candidates at full precision.",
};

// What the dialog says in place of Confirm while a field it sent was not applied.
const NOT_TAKEN = "This server does not take a class or scope yet; nothing was changed.";

/** A figure in milliseconds, or "not measured" with none. */
const ms = (value: number | null | undefined) =>
  typeof value === "number" ? `${fmtInt(Math.round(value))} ms` : "not measured";

/** What the dry run says the change takes, a label and its value a row, then each warning
 *  with the setting it is weighed against. */
function DryRunFigures({ dry }: { dry: VectorDryRun }) {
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

/** The latest dry run: of `pick`, out while it has neither an answer nor an error. */
type Dry = { pick: Choice; answer?: VectorSearchSetAnswer; error?: unknown };

/**
 * The change of one scope's method. It opens on the first method the threshold watch
 * recommends that the server does not refuse now, else the one the scope holds, and offers
 * the class default (which clears the scope's override) while the scope has one. It sends a
 * dry run only once the pick differs from what the scope holds and is not refused, or at
 * once for a failed build, which Retry build starts again; every new pick aborts the dry run
 * before it, so only the latest answer shows. Confirm sends the same change for real once
 * that dry run answered, with every field it sent applied; Cancel sends nothing.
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
  const [dry, setDry] = useState<Dry | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // The live region's sentence: the dry run's answer as it lands, cleared while one is out.
  // A failure stays out of it: its alert announces it.
  const [said, setSaid] = useState("");
  const again = scope.phase === "failed" && pick === current;
  // A refused pick, which only an unbuilt default the dialog opens on can be, is not weighed.
  const differs = pick === "default" ? scope.source !== "default" : !refusal(pick) && (pick !== current || again);
  const target = vectorSetTarget(cls.vector_class, scope.scope);
  const options = { vectorClass: cls.vector_class, scope: scope.scope };

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setSaid("");
      if (!differs) {
        setDry(null);
        return;
      }
      setDry({ pick });
      vectorSearchSet(id, pick, { ...options, dryRun: true, signal })
        .then((answer) => {
          if (!live()) return;
          setDry({ pick, answer });
          setSaid("Cost calculated");
        })
        .catch((e: unknown) => {
          if (live()) setDry({ pick, error: e });
        });
    },
    [pick, differs],
  );

  const answer = dry?.pick === pick ? dry.answer : undefined;
  const calculating = !!dry && dry.pick === pick && !dry.answer && dry.error === undefined;
  // A server that ignored the class or the scope would set the documents whole namespace.
  const ignored = answer ? notApplied(answer, Object.keys(target)) : [];
  const ready = differs && !!answer && ignored.length === 0 && !busy;

  const confirm = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      const done = await vectorSearchSet(id, pick, options);
      // Another admin may have set the same method since the dry run: nothing was written.
      toast(done.changed ? "Vector search method set" : "Already set; nothing changed", "ok");
      onClose(true);
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  const name = `${CLASS_LABEL[cls.vector_class] ?? cls.vector_class}, ${scopeLabel(scope)}`;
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
          {`Now: ${METHOD_LABEL[scope.configured] ?? scope.configured}; ${servingText(scope)}`}
          {followsUnbuilt(scope) ? "." : `; ${progressText(scope)}.`}
        </p>
        <ChoiceGroup<Choice>
          label="Method"
          value={pick}
          onChange={setPick}
          options={[
            ...(scope.source !== "default"
              ? [
                  {
                    value: "default" as const,
                    label: `Class default (${METHOD_LABEL[cls.default] ?? cls.default})`,
                    hint: "Clears this scope's method, so it follows the class default.",
                  },
                ]
              : []),
            ...METHODS.map((m) => ({
              value: m,
              label: METHOD_LABEL[m],
              hint: DOES[m],
              unavailable: refusal(m),
            })),
          ]}
        />
        <section aria-label="Dry run" aria-busy={calculating || undefined} className="space-y-2">
          {!differs ? (
            <p className="m-0 text-sm text-text-muted">
              This is what the scope holds. Pick another method to see what the change takes.
            </p>
          ) : calculating ? (
            <p className="m-0 text-sm text-text-muted">Calculating what the change takes…</p>
          ) : dry?.error !== undefined ? (
            <Failure error={dry.error} />
          ) : answer?.dry_run ? (
            <DryRunFigures dry={answer.dry_run} />
          ) : null}
          {ignored.length > 0 && <Alert role="alert" state="danger" text={NOT_TAKEN} />}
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
