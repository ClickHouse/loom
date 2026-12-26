/**
 * Remove a live source: a dry run first, whose summary is the server's sentence of what
 * goes (the source, its stored credential, its operations, its cards), then the removal,
 * once the source's name is typed again. A dry run that finds no source (another admin
 * removed it since the list was read) shows the server's sentence with Close alone. The
 * removal retires the source's cards inside the call, so it waits the long-call bound.
 */
import { useEffect, useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { removeLiveSource, type LiveRemoveAnswer, type LiveSourceRow } from "../../api/live";
import { Alert } from "../../components/ui/Alert";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { refusalLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { REMOVED, unanswered } from "../../lib/liveSources";

type Ns = { org: string; namespace: string };

export function LiveRemoveDialog({
  id,
  row,
  reload,
  onClose,
}: {
  id: Ns;
  row: LiveSourceRow;
  /** Reads the list again; answers its rows, or null when the read failed. */
  reload: () => Promise<LiveSourceRow[] | null>;
  /** Closes the dialog; the tab reads the list again. */
  onClose: () => void;
}) {
  const ids = useId();
  const mounted = useMounted();
  const [preview, setPreview] = useState<LiveRemoveAnswer | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  const { org, namespace } = id;
  const name = row.name;
  // The dry run found the source gone: there is nothing to confirm.
  const gone = preview !== null && !preview.removed;
  useEffect(() => {
    const ctl = new AbortController();
    setError(null);
    removeLiveSource({ org, namespace }, name, false, { signal: ctl.signal })
      .then((a) => {
        if (!ctl.signal.aborted) setPreview(a);
      })
      .catch((e: unknown) => {
        if (!ctl.signal.aborted) setError(refusalLine(e));
      });
    return () => ctl.abort();
  }, [org, namespace, name, nonce]);

  const apply = async () => {
    if (busy || typed !== row.name) return;
    setBusy(true);
    setError(null);
    try {
      const a = await removeLiveSource(id, row.name, true);
      if (mounted.current) setDone(a.summary || REMOVED);
    } catch (e) {
      if (!mounted.current) return;
      if (unanswered(e)) {
        // The server may have finished: the list read again says whether it did.
        const rows = await reload();
        if (!mounted.current) return;
        if (rows && !rows.some((r) => r.name === row.name)) setDone(REMOVED);
        else setError(refusalLine(e));
      } else setError(refusalLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Remove live source"
      description={row.name}
      className="w-full max-w-[560px]"
    >
      <form
        aria-label="Remove live source"
        onSubmit={(e) => {
          e.preventDefault();
          void apply();
        }}
      >
        <div className="space-y-4">
          {/* Mounted before it has text, so the summary is announced when it arrives. */}
          <div role="status" className="text-sm">
            {done ?? (preview ? preview.summary : error ? "" : "Reading what would be removed…")}
          </div>
          {!done && preview?.removed && (
            <TextField
              id={`${ids}-confirm`}
              label={`Type ${row.name} to confirm`}
              value={typed}
              onChange={setTyped}
              autoComplete="off"
            />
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
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            {done || gone ? "Close" : "Cancel"}
          </Button>
          {!done && !gone && (
            <BusyButton type="danger" htmlType="submit" busy={busy} disabled={!preview || typed !== row.name}>
              Remove
            </BusyButton>
          )}
        </ModalFooter>
      </form>
    </Modal>
  );
}
