import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { vectorSearchSet, type VectorSearchMethod, type VectorSearchSetAnswer, type VectorSearchStatus } from "../api";
import { toast } from "../components/Toast";
import { Alert, ChoiceGroup, MetaList, MetaRow } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { errorLine } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { CLASS_LABEL, DOCUMENT_METHOD_LABEL, size, phaseOf, scopeLabel } from "../lib/vectorMethods";

// The methods a namespace's documents take, each with what it does.
const METHODS: readonly VectorSearchMethod[] = ["brute_force", "hnsw"];
const DOES: Record<VectorSearchMethod, string> = {
  brute_force: "Compares the query with every chunk of the namespace. Highest recall; time grows with the namespace.",
  hnsw: "Takes candidates from a graph index loaded in ClickHouse memory and ranks them at full precision. Searches with a tag, date, class, format or source filter keep scanning.",
};

/** A recall as the count of every 1,000 true top-ten results a method found. */
const perThousand = (recall: number) => fmtInt(Math.round(recall * 1000));

/** A time in milliseconds, to one decimal. */
const ms = (value: number) => String(Math.round(value * 10) / 10);

/** Whole minutes, at least one. */
const minutes = (seconds: number) => {
  const m = Math.max(1, Math.round(seconds / 60));
  return m === 1 ? "about 1 minute" : `about ${fmtInt(m)} minutes`;
};

/** The method the dialog opens on: the first method the threshold watch recommends, when
 *  the namespace's documents take it now, else the one they hold. The watch recommends the
 *  class's scan as it reads, compressed or exact, which `brute_force` sets. */
function firstPick(status: VectorSearchStatus): VectorSearchMethod {
  const first = status.recommended?.[0];
  if (first === "codes_first" || first === "exact") return "brute_force";
  if (first === "hnsw" && (status.eligible || status.method === "hnsw")) return "hnsw";
  return status.method;
}

/** What the dry run of `method` says the change takes, from its answer: an index's storage,
 *  memory and build time and what the benchmark measured of it; for the scan, the index's
 *  sizes it frees. */
function DryRunLines({ method, answer }: { method: VectorSearchMethod; answer: VectorSearchSetAnswer }) {
  if (method === "brute_force")
    return (
      <MetaList>
        <MetaRow label="Index">Removed; searches use the scan within about 30 seconds</MetaRow>
        <MetaRow label="Storage">{size(answer.index_bytes ?? 0)} freed</MetaRow>
        <MetaRow label="Memory">{size(answer.memory_bytes ?? 0)} of ClickHouse memory freed</MetaRow>
      </MetaList>
    );
  const cost = answer.estimate;
  const row = answer.reference;
  return (
    <MetaList>
      <MetaRow label="Storage">{size(cost.storage_bytes)} more on disk</MetaRow>
      <MetaRow label="Memory">{size(cost.memory_bytes)} of ClickHouse memory, loaded</MetaRow>
      <MetaRow label="Build time">{minutes(cost.build_seconds)}</MetaRow>
      <MetaRow label="Search p95">
        {row
          ? `${ms(row.p95_hnsw_ms)} ms against ${ms(row.p95_brute_force_ms)} ms for the scan, in the benchmark at ${fmtInt(row.chunks)} chunks`
          : "not measured at this vector width"}
      </MetaRow>
      <MetaRow label="Recall">
        {row
          ? `${perThousand(row.recall_hnsw)} of every 1,000 true top-ten results`
          : "checked on this namespace's own chunks before it serves"}
      </MetaRow>
    </MetaList>
  );
}

/** The latest dry run: of `method`, out while it has neither an answer nor an error. */
type Dry = { method: VectorSearchMethod; answer?: VectorSearchSetAnswer; error?: unknown };

/**
 * The change of a namespace's document method. It opens on the first recommended method
 * the namespace takes, else the one it holds, and sends a dry run only once the pick
 * differs from it, or at once for a failed build, which Retry build starts again; every
 * new pick aborts the dry run before it, so only the latest answer shows. Confirm sends
 * the same change for real, once that dry run answered without a refusal; Cancel sends
 * nothing.
 */
export function VectorSearchChangeDialog({
  id,
  status,
  onClose,
}: {
  id: { org: string; namespace: string };
  status: VectorSearchStatus;
  onClose: (changed: boolean) => void;
}) {
  const failed = phaseOf(status) === "failed";
  const [pick, setPick] = useState<VectorSearchMethod>(() => firstPick(status));
  const [dry, setDry] = useState<Dry | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // The live region's sentence: the dry run's answer as it lands, cleared while a dry run
  // is out and when the pick returns to the method held, so every answer is said.
  const [said, setSaid] = useState("");
  const again = failed && pick === status.method;
  const differs = pick !== status.method || again;

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setSaid("");
      if (!differs) {
        setDry(null);
        return;
      }
      setDry({ method: pick });
      vectorSearchSet(id, pick, true, { signal })
        .then((answer) => {
          if (!live()) return;
          setDry({ method: pick, answer });
          setSaid("Cost calculated");
        })
        .catch((e: unknown) => {
          if (!live()) return;
          setDry({ method: pick, error: e });
          setSaid(errorLine(e, { read: true }));
        });
    },
    [pick, differs],
  );

  const answer = dry?.method === pick ? dry.answer : undefined;
  const calculating = !!dry && dry.method === pick && !dry.answer && dry.error === undefined;
  // A dry run whose answer refuses the index: the server's sentence, and no Confirm.
  const refusal = pick === "hnsw" && answer && !answer.eligible ? answer.refusal || "" : "";
  const ready = differs && !!answer && !refusal && !busy;

  const confirm = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      const done = await vectorSearchSet(id, pick, false);
      // Another admin may have set the same method since the dry run: nothing was written.
      toast(
        !done.changed ? "Already set; nothing changed" : pick === "hnsw" ? "Index build started" : "Index removed",
        "ok",
      );
      onClose(true);
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  const scope = scopeLabel({ scope: "" });
  return (
    <Modal
      open
      layer="confirm"
      onOpenChange={(open) => !open && onClose(false)}
      title={`Change method: ${CLASS_LABEL.documents}, ${scope}`}
      className="w-full max-w-[520px]"
    >
      <div className="space-y-3">
        <ChoiceGroup
          label="Method"
          value={pick}
          onChange={setPick}
          options={METHODS.map((m) => ({
            value: m,
            label: DOCUMENT_METHOD_LABEL[m],
            hint: DOES[m],
            // Refused now; the method the namespace holds stays offered.
            unavailable: m === "hnsw" && !status.eligible && status.method !== "hnsw" ? status.refusal : undefined,
          }))}
        />
        <section aria-label="Dry run" aria-busy={calculating || undefined} className="space-y-2">
          {!differs ? (
            <p className="m-0 text-sm text-text-muted">
              This is the method the namespace holds. Pick another to see what the change takes.
            </p>
          ) : calculating ? (
            <p className="m-0 text-sm text-text-muted">Calculating what the change takes…</p>
          ) : dry?.error !== undefined ? (
            <Alert role="alert" state="danger" text={errorLine(dry.error, { read: true })} />
          ) : answer ? (
            <>
              <DryRunLines method={pick} answer={answer} />
              {refusal && <Alert role="alert" state="danger" text={refusal} />}
            </>
          ) : null}
        </section>
        {error !== null && <Alert role="alert" state="danger" text={errorLine(error)} />}
        <p role="status" className="sr-only">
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
