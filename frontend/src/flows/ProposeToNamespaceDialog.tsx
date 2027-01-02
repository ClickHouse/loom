import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import {
  anonymizes,
  getMemory,
  getNamespace,
  proposeMemoryTo,
  type Identity,
  type MemoryDetail,
  type MyNamespaceEntry,
  type WhoAmI,
} from "../api";
import { callReason } from "../lib/callReason";
import { toastCommitted } from "../lib/errorWords";
import { isPublicationPending } from "../lib/errors";
import { isCollectionName } from "../lib/namespace";
import { roleOnNamespace, useNamespaceRoleRead, type NamespaceRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { confirmMemoryWrite, openProposals, proposalRefusal, proposalSent } from "./confirmMemoryWrite";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert } from "../components/ui";

interface Props {
  onClose: () => void;
  /** Where the memory is read: its org and namespace. */
  source: Identity;
  memoryKey: string;
  destination?: string;
  /** The row as the drawer read it: its value and fields go into the proposal. */
  row: MemoryDetail;
}

/** What a live copy or a proposal of a memory whose expiry removes its text says: the copy
 *  carries that expiry. */
export const COPY_TEXT_EXPIRES = "The copy's text is removed when this memory's expiry passes.";

/** What the dialog says when the memory is no longer the version its drawer shows. */
export const MEMORY_CHANGED =
  "This memory changed since it was opened, so nothing was proposed. Reload it and try again.";

/** A row's version as text: the number is rounded past 2^53. */
const versionOf = (row: MemoryDetail) => row.version_text ?? String(row.version ?? "");

/** Whether a second read answers the row the drawer shows: its id, its version and its
 *  value, which a scrub in place changes under the same version. */
const sameRow = (now: MemoryDetail, row: MemoryDetail) =>
  now.memory_id === row.memory_id &&
  versionOf(now) === versionOf(row) &&
  JSON.stringify(now.value) === JSON.stringify(row.value);

/** The namespaces a memory of `source` may be proposed or copied to, each with the caller's
 *  role there: another memory namespace the caller may write (`callReason`), not a request to
 *  join. A repository, a tracker and a collection take no memory from another namespace. */
export function memoryTargets(
  rows: MyNamespaceEntry[],
  whoami: WhoAmI | null,
  source: string,
): { namespace: string; role: NamespaceRole }[] {
  return rows.flatMap((r) => {
    const role = roleOnNamespace(whoami, rows, r.namespace);
    const offered =
      role !== null &&
      role !== "none" &&
      r.namespace !== source &&
      r.status !== "pending" &&
      (r.kind ?? "memory") === "memory" &&
      !isCollectionName(r.namespace) &&
      callReason("memory.set", { role, loading: false, rows }, whoami, r.namespace) === null;
    return offered ? [{ namespace: r.namespace, role }] : [];
  });
}

export function ProposeToNamespaceDialog({ onClose, source, memoryKey, row, destination = "" }: Props) {
  const whoami = useStore((s) => s.whoami);
  const { rows, loading } = useNamespaceRoleRead(source.namespace);
  const targets = rows ? memoryTargets(rows, whoami, source.namespace) : [];
  const [selected, setTarget] = useState(destination);
  const target = targets.some((t) => t.namespace === selected) ? selected : "";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const onSubmit = async () => {
    if (target === "" || busy) return;
    setBusy(true);
    setError(null);
    try {
      // A restricted namespace reads as missing to whoever holds no grant on it, so the
      // proposal names its source only when the source reads as standard.
      const from = await getNamespace(source).catch(() => null);
      const named = from?.classification === "standard" ? source.namespace : null;
      // The proposal is the row the server serves now, and only when that is the row the
      // drawer shows: a memory written or scrubbed since, or one that reads as gone, is
      // not proposed.
      const now = await getMemory(source, memoryKey);
      if (!now.found || !sameRow(now, row)) throw new Error(MEMORY_CHANGED);
      const r = await proposeMemoryTo(source.org, named, target, memoryKey, now);
      confirmMemoryWrite(source.org, target, memoryKey, r, "propose");
    } catch (e) {
      // Stored, with only the lists behind: the dialog closes as after a success.
      if (!isPublicationPending(e)) {
        setError(proposalRefusal(e, target, memoryKey));
        setBusy(false);
        return;
      }
      toastCommitted(e, proposalSent(target), { action: openProposals(source.org, target, memoryKey) });
    }
    onClose();
  };

  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title="Propose to namespace"
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void onSubmit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Proposes <span className="font-mono text-text">{memoryKey}</span> from{" "}
            <span className="font-mono text-text">{source.namespace}</span> to another namespace, under the same key. An
            admin decides in its Review queue. Teammates can read it during review. Agents recall it only after
            approval. The original stays here.
            {anonymizes(row) && <> {COPY_TEXT_EXPIRES}</>}
          </p>
          <Select
            id="propose-target-namespace"
            label="Destination namespace (you can write to)"
            value={target || undefined}
            onSelect={setTarget}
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
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={target === "" || busy} loading={busy}>
            Propose memory
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
