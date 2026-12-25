/**
 * An org's deletion: the dialog that asks for it, the receipt it answers, and the org
 * admin's own panel on Users › Operator access. org.delete suspends the org and schedules
 * its deletion after the deployment's grace, in which a platform admin cancels it by
 * reactivating the org; a platform admin may start it at once with a reason
 * (docs/architecture/cells.md, "Deleting an org").
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { deleteOrg, type OrgDeleted } from "../../api/orgs";
import { humanizeError } from "../../lib/errorWords";
import { CopyButton } from "../../components/CopyButton";
import { ListTime } from "../../components/ui/ListTime";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { Alert, Panel, SectionHeading } from "../../components/ui";

/** Asks for org `name`'s deletion once its name is typed. `canStartNow` offers a platform
 *  admin the start at once, which needs a reason. */
export function DeleteOrgDialog({
  name,
  canStartNow,
  onClose,
  onDeleted,
}: {
  name: string;
  canStartNow: boolean;
  onClose: () => void;
  onDeleted: (org: OrgDeleted) => void;
}) {
  const [typed, setTyped] = useState("");
  const [now, setNow] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = typed === name && (!now || reason.trim() !== "") && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      onDeleted(await deleteOrg(name, now, reason.trim()));
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Delete ${name}`}
      className="w-full max-w-[560px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            The org is suspended at once: every call, worker pass and sign-in in it is refused. After the deployment's
            grace every row of the org is erased: its memories, documents, code indexes, accounts and grants. Until then
            a platform admin can cancel it by reactivating the org. A deletion cannot be undone, and the org's name is
            never given to another org. The audit trail is kept.
          </p>
          <TextField id="org-delete-confirm" label={`Type ${name} to confirm`} value={typed} onChange={setTyped} />
          {canStartNow && (
            <Checkbox label="Delete now, with no grace" checked={now} onCheckedChange={(x) => setNow(x === true)} />
          )}
          <TextAreaField
            id="org-delete-reason"
            label={now ? "Reason (kept in the audit log)" : "Reason (optional, kept in the audit log)"}
            value={reason}
            onChange={setReason}
            rows={2}
            maxLength={500}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!ready} loading={busy}>
            Delete org
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** The one-time receipt: it opens the deletion's progress with the org's name and no token,
 *  so it is shown while this dialog is open and kept nowhere. */
export function ReceiptDialog({ org, onClose }: { org: OrgDeleted; onClose: () => void }) {
  // With no router and no LOOM_PUBLIC_BASE_URL the server answers the path alone, which is
  // this dashboard's own server.
  const page = new URL(org.receipt_url, window.location.origin).href;
  const holds = org.legal_holds ?? [];
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={`Deletion receipt for ${org.name}`}
      className="w-full max-w-[600px]"
    >
      <div className="space-y-4">
        <Alert
          state="warning"
          text={
            <>
              <strong>Shown once.</strong> Copy the receipt now; closing this dialog leaves no copy of it here
              {org.emailed && ", though it was mailed to your sign-in address too"}.
            </>
          }
        />
        <p className="text-sm text-text-muted leading-relaxed">
          {org.delete_after ? (
            <>
              The deletion starts <ListTime time={org.delete_after} />.{" "}
            </>
          ) : (
            "The deletion has started. "
          )}
          The receipt page, with the org's name and this receipt, shows its schedule, then its progress, then the count
          that found nothing of the org left.
        </p>
        <code className="block break-all rounded-lg bg-surface-2 p-3 font-mono text-xs">{org.receipt}</code>
        <CopyButton text={org.receipt} label="Copy receipt" ariaLabel="Copy the deletion receipt" />
        <p className="text-sm">
          Receipt page: <span className="font-mono text-xs break-all">{page}</span>
        </p>
        {holds.length > 0 && (
          <Alert
            state="info"
            text={`The org's legal holds go with it: ${holds.map((h) => `${h.hold_id} on ${h.namespace}`).join(", ")}.`}
          />
        )}
      </div>
      <ModalFooter>
        <Button type="primary" htmlType="button" onClick={onClose}>
          Done
        </Button>
      </ModalFooter>
    </Modal>
  );
}

/** Users › Operator access › Delete org: an org admin's deletion of its own org, which
 *  always takes the grace. Its own token is refused once the org is suspended. */
export function DeleteOrg({ org }: { org: string }) {
  const [asking, setAsking] = useState(false);
  const [deleted, setDeleted] = useState<OrgDeleted | null>(null);
  return (
    <Panel>
      <SectionHeading
        label="Delete org"
        level={2}
        caption="Suspends the org now and erases all of it after the deployment's grace, in which the operator can cancel it."
      />
      {deleted ? (
        <p className="mt-3 text-sm">
          {deleted.delete_after ? (
            <>
              {org} is suspended, and its deletion starts <ListTime time={deleted.delete_after} />.
            </>
          ) : (
            `${org} is being deleted.`
          )}
        </p>
      ) : (
        <div className="mt-3">
          <Button type="danger" htmlType="button" onClick={() => setAsking(true)}>
            Delete org…
          </Button>
        </div>
      )}
      {asking && (
        <DeleteOrgDialog
          name={org}
          canStartNow={false}
          onClose={() => setAsking(false)}
          onDeleted={(row) => {
            setAsking(false);
            setDeleted(row);
          }}
        />
      )}
      {deleted?.receipt && <ReceiptDialog org={deleted} onClose={() => setDeleted({ ...deleted, receipt: "" })} />}
    </Panel>
  );
}
