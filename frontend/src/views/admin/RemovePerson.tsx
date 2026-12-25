/**
 * Users › Remove person: an org admin removes a person from the org in one call
 * (`person.remove`). Their sessions, tokens, connected accounts and grants end, their own
 * namespaces are erased, and the answer names an erasure for each receipt and the shared
 * namespaces that still hold what they wrote there.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { removePerson, type PersonRemoved } from "../../api/person";
import { humanizeError } from "../../lib/errorWords";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { Alert } from "../../components/ui";

/** Asks for `subject`'s removal from `org` once their name is typed. */
export function RemovePersonDialog({
  org,
  subject,
  onClose,
  onRemoved,
}: {
  org: string;
  subject: string;
  onClose: () => void;
  onRemoved: (removed: PersonRemoved) => void;
}) {
  const [typed, setTyped] = useState("");
  const [eraseRows, setEraseRows] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = typed === subject && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      onRemoved(await removePerson(org, subject, eraseRows));
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Remove ${subject}`}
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
            Their sessions and tokens in {org} stop working, with the tokens they made and their connected accounts.
            Every grant they hold is revoked and their org admin role removed. Their own namespaces are erased and their
            account released, so it cannot sign in again. What they wrote into shared namespaces stays. The last org
            admin of {org} can't be removed. This cannot be undone.
          </p>
          <TextField
            id="person-remove-confirm"
            label={`Type ${subject} to confirm`}
            value={typed}
            onChange={setTyped}
          />
          <Checkbox
            label="Also erase the rows filed under their user id across the org"
            checked={eraseRows}
            onCheckedChange={(x) => setEraseRows(x === true)}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!ready} loading={busy}>
            Remove person
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** What a removal did: its erasures, to read on the Erasures page, and the shared namespaces
 *  that hold what the person wrote there. */
export function RemovedDialog({ removed, onClose }: { removed: PersonRemoved; onClose: () => void }) {
  const left = removed.memories_written_left;
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={`${removed.subject} removed`}
      className="w-full max-w-[600px]"
    >
      <div className="space-y-3 text-sm">
        <p>
          {removed.sessions} sessions, {removed.tokens} tokens they made and {removed.grants_revoked} grants ended.
        </p>
        {removed.erasure_ids.length > 0 ? (
          <div>
            <p>Erasures, each with its receipt on the Erasures page:</p>
            <ul className="list-disc pl-5 font-mono text-xs">
              {removed.erasure_ids.map((id) => (
                <li key={id}>{id}</li>
              ))}
            </ul>
          </div>
        ) : (
          <p>They held no namespace of their own, so nothing was erased.</p>
        )}
        {left === null ? (
          <Alert state="warning" text="The shared namespaces that hold what they wrote could not be read." />
        ) : left.length > 0 ? (
          <div>
            <p>
              Shared namespaces that still hold memories they wrote; delete them there, or erase the namespace, if they
              should go too:
            </p>
            <ul className="list-disc pl-5">
              {left.map((w) => (
                <li key={w.namespace}>
                  <span className="font-mono text-xs">{w.namespace}</span>: {w.memories}
                </li>
              ))}
            </ul>
            {removed.memories_written_left_truncated && <p>More namespaces hold some than are listed.</p>}
          </div>
        ) : null}
      </div>
      <ModalFooter>
        <Button type="primary" htmlType="button" onClick={onClose}>
          Done
        </Button>
      </ModalFooter>
    </Modal>
  );
}

/** The row's Remove person, for an org admin of `org`. */
export function RemovePersonAction({
  org,
  subject,
  onRemoved,
}: {
  org: string;
  subject: string;
  onRemoved: () => void;
}) {
  const [asking, setAsking] = useState(false);
  const [removed, setRemoved] = useState<PersonRemoved | null>(null);
  return (
    <>
      <Button
        type="secondary"
        htmlType="button"
        aria-label={`Remove person: ${subject}`}
        onClick={() => setAsking(true)}
      >
        Remove person
      </Button>
      {asking && (
        <RemovePersonDialog
          org={org}
          subject={subject}
          onClose={() => setAsking(false)}
          onRemoved={(row) => {
            setAsking(false);
            setRemoved(row);
          }}
        />
      )}
      {removed && (
        <RemovedDialog
          removed={removed}
          onClose={() => {
            setRemoved(null);
            onRemoved();
          }}
        />
      )}
    </>
  );
}
