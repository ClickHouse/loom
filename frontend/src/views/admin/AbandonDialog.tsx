import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { abandonAbsorb } from "../../api/instance";
import type { DeploymentAbsorb } from "../../api/deployment";
import { humanizeError } from "../../lib/errorWords";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert } from "../../components/ui";
import { STATUS_STATE, useTransfer } from "./useTransfer";

/**
 * The abandon of an absorb begun here and not landed, as `loom instance absorb --abandon`
 * runs it: a plan of what it deletes, then, confirmed, the abandon, which the server's
 * worker runs. It deletes what the absorb's passes copied here, then its record and its
 * claim, and frees the orgs' names. Refused once the absorb landed or its Postgres copy
 * committed. `onClose` says whether the abandon ran.
 */
export function AbandonDialog({ absorb, onClose }: { absorb: DeploymentAbsorb; onClose: (done: boolean) => void }) {
  const { current, started, error, setError, running } = useTransfer();
  const [sending, setSending] = useState(false);
  const orgs = absorb.orgs.join(", ") || "no org";
  const run = async (apply: boolean) => {
    if (apply) {
      const ok = await confirmAction({
        title: "Abandon this absorb?",
        message: `Deletes what its passes copied here of ${orgs}, then its record and its claim: their names are free here again. Run no pass of it meanwhile; its source keeps everything.`,
        confirmLabel: "Abandon",
        danger: true,
      });
      if (!ok) return;
    }
    setSending(true);
    setError(null);
    try {
      started(await abandonAbsorb(absorb.absorb_id, apply));
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setSending(false);
    }
  };
  const done = current?.apply === true && current.status === "done";
  const busy = sending || running;
  const lines = current?.result.lines ?? [];
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !sending && onClose(done)}
      title="Abandon an absorb"
      className="w-full max-w-[680px]"
    >
      <div className="space-y-4">
        <p className="text-sm text-text-muted leading-relaxed">
          The absorb of {orgs} from deployment {absorb.deployment_id} has not landed. Abandoning it deletes what its
          passes copied here and lets go of the orgs' names. Plan first to see what it deletes.
        </p>
        {current && (
          <div className="space-y-2">
            <div className="text-sm flex items-center gap-2">
              {current.apply ? "Abandon" : "Plan"}:{" "}
              <Badge text={current.status} state={STATUS_STATE[current.status] ?? "neutral"} size="sm" />
            </div>
            {lines.length > 0 && (
              <pre className="max-h-[280px] text-xs font-mono bg-surface-2 rounded-lg p-3 overflow-auto whitespace-pre-wrap">
                {lines.join("\n")}
              </pre>
            )}
            {current.error && <Alert role="alert" state="danger" text={current.error} />}
          </div>
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={sending} onClick={() => onClose(done)}>
          Close
        </Button>
        <Button type="secondary" htmlType="button" disabled={busy || done} onClick={() => void run(false)}>
          Plan
        </Button>
        <Button type="danger" htmlType="button" disabled={busy || done} onClick={() => void run(true)}>
          Abandon
        </Button>
      </ModalFooter>
    </Modal>
  );
}
