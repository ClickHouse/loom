import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import { memoryKeyError } from "./memoryKeyError";
import { useSharedWriteRule } from "./useSharedWriteRule";
import { copyMemoryTo, type Identity } from "../api";
import { humanizeError } from "../lib/errorWords";
import { useNamespaceRoleRead } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { COPY_TEXT_EXPIRES, memoryTargets } from "./ProposeToNamespaceDialog";
import { toast } from "../components/Toast";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, fieldError } from "../components/ui";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  onPropose: (namespace: string) => void;
  // The memory's current location (org + source namespace).
  source: Identity;
  memoryKey: string;
  /** False for a memory no search returns (a 'high' one or an episodic one): its copy has
   *  no search document either. */
  searchable: boolean;
  /** The memory's expiry removes its text: a live copy and a proposal both carry it. */
  textExpires: boolean;
}

export function CopyToNamespaceDialog({
  open,
  onOpenChange,
  onPropose,
  source,
  memoryKey,
  searchable,
  textExpires,
}: Props) {
  // The same namespaces Propose to namespace offers.
  const whoami = useStore((s) => s.whoami);
  const { rows, loading } = useNamespaceRoleRead(source.namespace);
  const targets = rows ? memoryTargets(rows, whoami, source.namespace) : [];
  const [target, setTarget] = useState("");
  const [newKey, setNewKey] = useState("");
  const [rationale, setRationale] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const reset = () => {
    setTarget("");
    setNewKey("");
    setRationale("");
    setError(null);
    setBusy(false);
  };

  const keyError = memoryKeyError(newKey);

  const rule = useSharedWriteRule(source.org, open ? target : "");
  const review = rule === "review";
  const canSubmit =
    targets.some((t) => t.namespace === target) && rule !== "checking" && (review || !keyError) && !busy;

  const onSubmit = async () => {
    if (!canSubmit) return;
    if (review) {
      close(false);
      onPropose(target);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await copyMemoryTo(source, memoryKey, target, {
        targetKey: newKey.trim() || undefined,
        rationale: rationale.trim() || undefined,
      });
      toast(`Copied to ${res.target_namespace} as ${res.target_key}`, "ok");
      reset();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };

  const close = (v: boolean) => {
    if (!v) reset();
    onOpenChange(v);
  };

  return (
    <Modal open={open} onOpenChange={close} title="Copy live to namespace" className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void onSubmit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Copy <span className="font-mono text-text">{memoryKey}</span> from{" "}
            <span className="font-mono text-text">{source.namespace}</span>. The original stays here.
            {!review && (
              <>
                {" "}
                A live copy links back to it and skips review.{" "}
                {searchable ? "Agents can search for the copy immediately." : "This copy will stay out of search."} For
                admin review first, choose Propose to namespace.
              </>
            )}
            {textExpires && <> {COPY_TEXT_EXPIRES}</>}
          </p>
          <Select
            id="copy-target-namespace"
            label="Destination namespace (you can write to)"
            value={target || undefined}
            onSelect={(value) => {
              setTarget(value);
              setError(null);
            }}
            disabled={rows === null}
            placeholder={
              loading
                ? "Loading namespaces"
                : rows === null
                  ? "Couldn't load your namespaces"
                  : targets.length === 0
                    ? "No other namespace you can write to"
                    : "Select a namespace…"
            }
          >
            {targets.map((t) => (
              <Select.Item key={t.namespace} value={t.namespace}>
                {t.namespace} · {t.role}
              </Select.Item>
            ))}
          </Select>
          {review ? (
            <Alert
              state="info"
              text={`${target} requires admin review. Open a proposal under the original key, ${memoryKey}. You can check it before sending.`}
            />
          ) : (
            <>
              <TextField
                id="copy-new-key"
                label="Key in destination (optional — defaults to the same key)"
                value={newKey}
                onChange={setNewKey}
                placeholder={memoryKey}
                {...fieldError("copy-new-key-error", keyError)}
              />
              <TextField
                id="copy-reason"
                label="Reason (optional — recorded on the audit log)"
                value={rationale}
                onChange={setRationale}
                placeholder="promoting a validated finding to the shared namespace"
              />
            </>
          )}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => close(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={!canSubmit} loading={busy}>
            {review ? "Open proposal form" : "Copy memory"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
