/**
 * Approve a pending version of a composite read by its digest. Before the checkbox it shows
 * what the person publishes to every reader of the namespace: the description, the
 * parameters, each part's op, namespace, request and bindings and, when a version serves
 * now, what this one changes; then the lint findings and the digest. A refusing finding
 * keeps the checkbox and Approve disabled, since the server would refuse the version.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { approveComposite, type CompositeEntry } from "../api/composites";
import { Alert } from "../components/ui/Alert";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { digestShort, entryDiff } from "../lib/composites";
import { errorLine } from "../lib/errorWords";
import { useMounted } from "../lib/hooks";
import { refusalFindings, refusalReason } from "../lib/liveSources";
import { ChangeList, LintList, ParamTable, PartList } from "../views/CompositeParts";

export const CANNOT_PUBLISH =
  "This version cannot be published: the lint refuses a text its card shows. Edit that text and set the composite again, then approve the new version.";

export const approveLabel = (digest: string) =>
  `I approve version ${digestShort(digest)} for every reader of this namespace`;

export function CompositeApproveDialog({
  id,
  entry,
  approved,
  onClose,
  onApproved,
}: {
  id: { org: string; namespace: string };
  /** The pending version, as a namespace admin's list answers it. */
  entry: CompositeEntry;
  /** The version serving under the name now, if any. */
  approved: CompositeEntry | null;
  onClose: () => void;
  onApproved: () => void;
}) {
  const mounted = useMounted();
  const [ticked, setTicked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [findings, setFindings] = useState<string[]>([]);
  const lint = entry.lint ?? [];
  const refused = lint.some((f) => f.action === "refuse");

  const confirm = async () => {
    if (busy || !ticked || refused) return;
    setBusy(true);
    setError(null);
    setFindings([]);
    try {
      await approveComposite(id, entry.name, entry.digest);
      if (mounted.current) onApproved();
    } catch (e) {
      if (!mounted.current) return;
      setError(errorLine(e));
      // The lint changed since the list was read: the server names what it refused.
      if (refusalReason(e) === "description_lint") setFindings(refusalFindings(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Approve ${entry.name}`}
      className="w-full max-w-[720px]"
    >
      <div className="space-y-4 text-sm">
        <p className="m-0">{entry.description}</p>
        <ParamTable entry={entry} />
        <PartList entry={entry} detail open />
        {approved && <ChangeList lines={entryDiff(approved, entry)} />}
        <LintList lint={lint} />
        {refused && <p className="m-0 text-danger">{CANNOT_PUBLISH}</p>}
        <p className="m-0">
          {"Digest "}
          <span className="font-mono break-all">{entry.digest}</span>
        </p>
        <Checkbox
          label={approveLabel(entry.digest)}
          checked={ticked}
          disabled={refused || busy}
          onCheckedChange={(c) => setTicked(c === true)}
        />
        {error && <Alert role="alert" state="danger" text={error} />}
        {findings.length > 0 && (
          <ul aria-label="Refused findings" className="m-0 list-disc pl-5 text-xs">
            {findings.map((f, i) => (
              <li key={i} className="font-mono break-words">
                {f}
              </li>
            ))}
          </ul>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          disabled={!ticked || refused}
          onClick={() => void confirm()}
        >
          Approve
        </BusyButton>
      </ModalFooter>
    </Modal>
  );
}
