import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { LONG_CALL_MS, type MemoryClearResult, clearAgentMemories, listMemories } from "../api";
import { useIdentity } from "../lib/state";
import { DELETED_STAY_REFUSED } from "../lib/deletedMemories";
import { humanizeError } from "../lib/errorWords";
import { knownUpstreamEdges } from "../lib/sharedReads";
import { COUNT_KEYS, forgetAdds } from "../lib/upstream";
import { useRestingOn } from "../lib/useRestingOn";
import { toast } from "../components/Toast";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert } from "../components/ui";

/** What a finished clear says: its counts, or none where the server withheld them
 *  (`rows_affected` `{}`, whose zeros count nothing). */
function forgotText(r: MemoryClearResult, agent: string): string {
  if (Object.keys(r.rows_affected).length === 0) return `Forgot the memories of ${agent}`;
  const locked = r.locked_skipped > 0 ? `; ${r.locked_skipped} locked kept` : "";
  const n = r.rows_affected["loom.memory"] ?? 0;
  return `Forgot ${n} memor${n === 1 ? "y" : "ies"} of ${agent}${locked}`;
}

/** Tombstone every memory one agent holds in the current namespace (memory.clear). The
 *  agent's name is typed again to confirm, as the server asks. */
export function ForgetMemoriesDialog({ agent, onClose }: { agent: string; onClose: () => void }) {
  const identity = useIdentity();
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = typed === agent && !busy;
  // What rests on the rows this retires, counted over the agent's first keys: one more than
  // are counted is read, so the count says "at least" when there are more.
  const [keys, setKeys] = useState<string[]>([]);
  useEffect(() => {
    if (knownUpstreamEdges(identity) === false) return;
    let live = true;
    listMemories(identity, COUNT_KEYS + 1, { agent, fields: ["memory_key"] })
      .then((r) => {
        if (live) setKeys(r.entries.map((e) => e.memory_key));
      })
      .catch(() => {
        /* nothing is said */
      });
    return () => {
      live = false;
    };
  }, [identity, agent]);
  const resting = useRestingOn(identity, keys);

  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      const r = await clearAgentMemories(identity, agent, AbortSignal.timeout(LONG_CALL_MS));
      toast(forgotText(r, agent), "ok");
      onClose();
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };

  return (
    <Modal open onOpenChange={(v) => !v && !busy && onClose()} title="Forget memories" className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Deletes every memory the agent <span className="font-mono text-text">{agent}</span> holds in{" "}
            <span className="font-mono text-text">{identity.namespace}</span>. Locked memories stay.{" "}
            {DELETED_STAY_REFUSED}
          </p>
          {resting && <p className="text-sm">{forgetAdds(resting.n, resting.atLeast)}</p>}
          <TextField id="forget-confirm" label={`Type ${agent} to confirm`} value={typed} onChange={setTyped} />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!ready} loading={busy}>
            Forget memories
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
