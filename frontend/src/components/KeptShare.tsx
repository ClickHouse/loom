// The memory drawer's line for a memory kept in the caller's own scope, and its Share with
// the readers its items admit, offered on the row's own label view (`label.can_share`). The
// share's dry run states how many readers of the target the items' lists leave out before
// the confirm sends the same call without it.
import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { type LabelView, type OutcomeAnswer, shareKept } from "../api/labels";
import { humanizeError } from "../lib/errorWords";
import { keptRowLine, SHARE_KEPT, shareCountLine } from "../lib/labelWords";
import { Skeleton } from "./Skeleton";
import { toast } from "./Toast";
import { Alert } from "./ui";
import { BusyButton } from "./ui/BusyButton";
import { Modal, ModalFooter } from "./ui/Modal";

/** What the dialog says of a memory that is no longer one the caller may share. */
export const SHARE_GONE = "This memory is no longer kept for you; nothing was shared.";

/** The line and, on `can_share`, the Share action, for a memory kept for the caller: one it
 *  may share (`can_share`) or ask to have published (`can_request_publication`). Nothing for
 *  any other row. */
export function KeptShare({
  org,
  memoryId,
  memoryKey,
  namespace,
  label,
  onShared,
}: {
  org: string;
  memoryId: string;
  memoryKey: string;
  /** The namespace the drawer reads the memory in: its target. */
  namespace: string;
  label: LabelView | null | undefined;
  /** The memory is shared: the drawer reads it again. */
  onShared: () => void;
}) {
  const [sharing, setSharing] = useState(false);
  if (!label?.can_share && !label?.can_request_publication) return null;
  return (
    <section className="space-y-1.5 text-sm" aria-label="Kept in your own scope">
      <p className="m-0">{keptRowLine(namespace)}</p>
      {label.can_share && (
        <Button type="secondary" htmlType="button" iconLeft="users" onClick={() => setSharing(true)}>
          {SHARE_KEPT}
        </Button>
      )}
      {sharing && (
        <ShareKeptDialog
          org={org}
          memoryId={memoryId}
          memoryKey={memoryKey}
          namespace={namespace}
          onClose={() => setSharing(false)}
          onShared={onShared}
        />
      )}
    </section>
  );
}

function ShareKeptDialog({
  org,
  memoryId,
  memoryKey,
  namespace,
  onClose,
  onShared,
}: {
  org: string;
  memoryId: string;
  memoryKey: string;
  namespace: string;
  onClose: () => void;
  onShared: () => void;
}) {
  const [count, setCount] = useState<OutcomeAnswer | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const stop = new AbortController();
    shareKept(org, memoryId, true, stop.signal).then(
      (a) => !stop.signal.aborted && (a.dry_run ? setCount(a) : setError(new Error(SHARE_GONE))),
      (e: unknown) => !stop.signal.aborted && setError(e),
    );
    return () => stop.abort();
  }, [org, memoryId]);

  const confirm = async () => {
    if (count === null || busy) return;
    setBusy(true);
    setError(null);
    try {
      if ((await shareKept(org, memoryId, false)).updated) {
        toast(`Shared ${memoryKey} with the readers its items admit`, "ok");
        onShared();
        onClose();
      } else setError(new Error(SHARE_GONE));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={SHARE_KEPT}
      className="w-full max-w-[560px]"
    >
      <div className="space-y-4">
        {error !== null && <Alert role="alert" state="danger" text={humanizeError(error, { read: count === null })} />}
        {count === null && error === null && <Skeleton className="h-8 w-full" />}
        {count !== null && <p className="m-0 text-sm">{shareCountLine(count, namespace)}</p>}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        {count !== null && (
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void confirm()}>
            Share
          </BusyButton>
        )}
      </ModalFooter>
    </Modal>
  );
}
