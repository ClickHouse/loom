/**
 * An org's deletion: the dialog that asks for it, the receipt it answers, and the org
 * admin's own panel on Users › Operator access. org.delete suspends the org and schedules
 * its deletion after the deployment's grace, in which a platform admin cancels it by
 * reactivating the org; a platform admin may start it at once with a reason
 * (docs/architecture/cells.md, "Deleting an org").
 */
import { useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { deleteOrg, staleVersion, type OrgDeleted } from "../../api/orgs";
import { humanizeError } from "../../lib/errorWords";
import { CopyButton } from "../../components/CopyButton";
import { ListTime } from "../../components/ui/ListTime";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { Alert, Panel, SectionHeading } from "../../components/ui";

/** Asks for org `name`'s deletion once its name is typed. `canStartNow` offers a platform
 *  admin the start at once, which needs a reason; `scheduled` asks only for that start, of a
 *  deletion already scheduled, which keeps its receipt. `version` is that of the row the
 *  page shows: an org changed since, such as one another admin reactivated, is refused, and
 *  `onStale` takes that refusal. */
export function DeleteOrgDialog({
  name,
  version,
  canStartNow,
  scheduled = false,
  onClose,
  onDeleted,
  onStale,
}: {
  name: string;
  version?: number;
  canStartNow: boolean;
  scheduled?: boolean;
  onClose: () => void;
  onDeleted: (org: OrgDeleted) => void;
  onStale?: (e: unknown) => void;
}) {
  const [typed, setTyped] = useState("");
  const [checked, setChecked] = useState(false);
  const now = scheduled || checked;
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = typed === name && (!now || reason.trim() !== "") && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      onDeleted(await deleteOrg(name, now, reason.trim(), version));
    } catch (e) {
      setBusy(false);
      if (onStale && staleVersion(e)) onStale(e);
      else setError(humanizeError(e));
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={scheduled ? `Start deleting ${name} now` : `Delete ${name}`}
      className="w-full max-w-[560px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          {scheduled ? (
            <p className="text-sm text-text-muted leading-relaxed">
              The rest of the grace is skipped: every row of the org is erased now, and nobody can cancel it any more. A
              deletion cannot be undone. The receipt already issued keeps working, and the audit trail is kept.
            </p>
          ) : (
            <p className="text-sm text-text-muted leading-relaxed">
              The org is suspended at once: every call, worker pass and sign-in in it is refused. After the deployment's
              grace every row of the org is erased: its memories, documents, code indexes, accounts and grants. Until
              then a platform admin can cancel it by reactivating the org. A deletion cannot be undone, and the org's
              name is never given to another org. The audit trail is kept.
            </p>
          )}
          <TextField id="org-delete-confirm" label={`Type ${name} to confirm`} value={typed} onChange={setTyped} />
          {canStartNow && !scheduled && (
            <Checkbox
              label="Delete now, with no grace"
              checked={checked}
              onCheckedChange={(x) => setChecked(x === true)}
            />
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
            {scheduled ? "Start deletion" : "Delete org"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** The receipt: it opens the deletion's progress with the org's name and no token, so it is
 *  shown while this dialog is open and kept nowhere. A platform admin can issue a new one in
 *  its place. */
export function ReceiptDialog({ org, onClose }: { org: OrgDeleted; onClose: () => void }) {
  // With no router and no LOOM_PUBLIC_BASE_URL the server answers the path alone, which is
  // this dashboard's own server.
  const page = new URL(org.receipt_url, window.location.origin).href;
  const holds = org.legal_holds ?? [];
  let stage: ReactNode = "The deletion has started. ";
  if (org.state === "deleted") stage = "Nothing of the org is left. ";
  else if (org.state === "suspended" && org.delete_after)
    stage = (
      <>
        The deletion starts <ListTime time={org.delete_after} />.{" "}
      </>
    );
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
              {org.emailed && ", though it was mailed to your sign-in address too"}. A platform admin can issue a new
              one, which replaces it.
            </>
          }
        />
        <p className="text-sm text-text-muted leading-relaxed">
          {stage}
          The receipt page, with the org's name and this receipt, shows its schedule, then its progress, then the count
          that found nothing of the org left.
        </p>
        <code className="block break-all rounded-lg bg-surface-2 p-3 font-mono text-xs">{org.receipt}</code>
        <CopyButton text={org.receipt} label="Copy receipt" ariaLabel="Copy receipt of the deletion" />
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
 *  always takes the grace. org.delete takes it only on an org admin's own token of the org
 *  (`authz.org_reach`) and refuses that token once the org is suspended. With sign-in off
 *  the deletion is refused, so the panel shows no button. */
export function DeleteOrg({ org, signInOff }: { org: string; signInOff: boolean }) {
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
      ) : signInOff ? (
        <p className="mt-3 text-sm text-text-muted">Deleting the org needs a server with sign-in on.</p>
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
