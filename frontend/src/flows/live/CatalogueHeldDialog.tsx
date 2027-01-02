/**
 * Confirm a held partition of a live source's entity catalogue: a refresh returned fewer of
 * its rows than the keep ratio of its last accepted count, so its previous records stayed
 * current. The dialog asks for the dry run first and shows what confirming accepts and about
 * how many records the next refresh retires; Confirm sends that preview's hash. When the
 * counts changed since (a later refresh held a new one), the refusal's new preview takes its
 * place for another Confirm and the card is read again. A partition that is no longer held
 * (another admin confirmed it, or its count recovered) closes the dialog with "Already
 * confirmed".
 */
import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { confirmLiveCatalogue, type LiveCatalogueConfirmAnswer, type LiveSourceRow } from "../../api/live";
import { Alert } from "../../components/ui/Alert";
import { BusyButton } from "../../components/ui/BusyButton";
import { MetaList, MetaRow } from "../../components/ui/Meta";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { ApiError } from "../../lib/errors";
import { refusalLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { refusalReason, unanswered } from "../../lib/liveSources";

type Ns = { org: string; namespace: string };

/** The held partition a Confirm opened the dialog for. */
export interface HeldPartitionRef {
  source: string;
  operation: string;
  /** "" for a catalogue that declares no partition column. */
  partition: string;
}

export const ALREADY_CONFIRMED = "Already confirmed";
export const CONFIRMED = "Confirmed: the catalogue refreshes at the worker's next check.";
export const PREVIEW_CHANGED = "The counts changed since this preview. Review the new counts and confirm again.";

/** What the dialog shows of a dry run, or of the preview a refusal carries. */
type Preview = Pick<LiveCatalogueConfirmAnswer, "accepted_rows" | "proposed_rows" | "would_retire" | "preview_sha256">;

/** The new preview a `preview_changed` refusal carries, or null. */
function refusedPreview(e: unknown): Preview | null {
  if (!(e instanceof ApiError) || refusalReason(e) !== "preview_changed") return null;
  const p = e.detail.preview as Record<string, unknown> | undefined;
  if (!p || typeof p.preview_sha256 !== "string") return null;
  return {
    accepted_rows: Number(p.accepted_rows),
    proposed_rows: Number(p.proposed_rows),
    would_retire: Number(p.would_retire),
    preview_sha256: p.preview_sha256,
  };
}

/** Whether the rows read again still hold the partition; null when the read failed or no
 *  longer shows the catalogue, which says nothing of the confirmation. */
function stillHeld(rows: readonly LiveSourceRow[] | null, held: HeldPartitionRef): boolean | null {
  const card = rows?.find((r) => r.name === held.source)?.catalogues?.find((c) => c.operation === held.operation);
  if (!card) return null;
  return card.partitions.some((p) => p.name === held.partition && Boolean(p.held));
}

export function CatalogueHeldDialog({
  id,
  held,
  reload,
  onClose,
}: {
  id: Ns;
  held: HeldPartitionRef;
  /** Reads the list again; answers its rows, or null when the read failed. */
  reload: () => Promise<LiveSourceRow[] | null>;
  /** Closes the dialog, with the line its card shows after it. */
  onClose: (note?: string) => void;
}) {
  const mounted = useMounted();
  const [preview, setPreview] = useState<Preview | null>(null);
  const [changed, setChanged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  const { org, namespace } = id;
  const { source, operation, partition } = held;
  useEffect(() => {
    const ctl = new AbortController();
    setError(null);
    confirmLiveCatalogue({ org, namespace }, source, operation, partition, "", { signal: ctl.signal })
      .then((a) => {
        if (!ctl.signal.aborted) setPreview(a);
      })
      .catch((e: unknown) => {
        if (ctl.signal.aborted) return;
        if (refusalReason(e) === "not_held") {
          void reload();
          onClose(ALREADY_CONFIRMED);
        } else setError(refusalLine(e));
      });
    return () => ctl.abort();
    // onClose and reload are the parent's; the dry run runs again only for another partition
    // or Retry.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [org, namespace, source, operation, partition, nonce]);

  const confirm = async () => {
    if (busy || !preview) return;
    setBusy(true);
    setError(null);
    try {
      await confirmLiveCatalogue(id, source, operation, partition, preview.preview_sha256);
      void reload();
      if (mounted.current) onClose(CONFIRMED);
    } catch (e) {
      if (!mounted.current) return;
      const fresh = refusedPreview(e);
      if (fresh) {
        setPreview(fresh);
        setChanged(true);
        void reload();
      } else if (refusalReason(e) === "not_held") {
        void reload();
        onClose(ALREADY_CONFIRMED);
      } else if (unanswered(e)) {
        // The server may have confirmed it: the card read again says whether it did.
        const still = stillHeld(await reload(), held);
        if (!mounted.current) return;
        if (still === false) onClose(CONFIRMED);
        else setError(refusalLine(e));
      } else setError(refusalLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const label = partition || "one partition";
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Confirm held partition"
      description={`${source} · ${operation} · ${label}`}
      className="w-full max-w-[560px]"
    >
      <form
        aria-label="Confirm held partition"
        onSubmit={(e) => {
          e.preventDefault();
          void confirm();
        }}
      >
        <div className="space-y-4">
          {/* Mounted before it has text, so the preview is announced when it arrives. */}
          <div role="status" className="text-sm">
            {preview || error ? "" : "Reading what confirming accepts…"}
          </div>
          {changed && <Alert role="alert" state="warning" text={PREVIEW_CHANGED} />}
          {preview && (
            <>
              <MetaList>
                <MetaRow label="Accepted rows">{preview.accepted_rows.toLocaleString()}</MetaRow>
                <MetaRow label="Proposed rows">{preview.proposed_rows.toLocaleString()}</MetaRow>
                <MetaRow label="Would retire">{`about ${preview.would_retire.toLocaleString()} records`}</MetaRow>
              </MetaList>
              <p className="m-0 text-sm text-text-muted">
                Confirming accepts the proposed count. The next refresh writes the partition in full and retires the
                records it no longer returns; they stay readable for the history window.
              </p>
            </>
          )}
          {error && (
            <div className="space-y-2">
              <Alert role="alert" state="danger" text={error} />
              {!preview && (
                <Button type="secondary" htmlType="button" onClick={() => setNonce((n) => n + 1)}>
                  Retry
                </Button>
              )}
            </div>
          )}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={() => onClose()}>
            Cancel
          </Button>
          <BusyButton type="primary" htmlType="submit" busy={busy} disabled={!preview}>
            Confirm
          </BusyButton>
        </ModalFooter>
      </form>
    </Modal>
  );
}
