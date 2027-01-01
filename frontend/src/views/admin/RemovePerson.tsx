/**
 * Users › Remove person: an org admin removes a person from the org in one call
 * (`person.remove`). The dialog lists the namespaces the removal erases, read from a dry
 * run, before anything is erased. Their sessions, tokens, connected accounts and grants
 * end, their own namespaces are erased, and the answer names each erasure, completed, with
 * its receipt, and the shared namespaces that still hold what they wrote or that they own.
 */
import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { previewRemoval, removePerson, type PersonRemoved } from "../../api/person";
import { ApiError } from "../../lib/errors";
import { humanizeError, refusalLine } from "../../lib/errorWords";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { Alert } from "../../components/ui";

// What person.remove refuses as no person (`principals.subject_refusal`, `has_aliases`).
const NO_PERSON_PREFIXES = ["sa:", "user:", "group:", "agent:", "platform:", "unmapped:"];
const NO_PERSON_NAMES = ["", "*", "everyone", "public"];

// The reasons of person.remove's own 503s (server/identity/app/person_remove.py), whose
// words say what ran and what to send next.
const UNFINISHED_REASONS = new Set(["erasure_unfinished", "removal_unfinished"]);

/** What a removal that stopped part way had finished, from its refusal's `erasure_ids` and
 *  `released`; null when it had finished neither. */
function finishedLine(err: unknown): string | null {
  if (!(err instanceof ApiError)) return null;
  const list = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
  const ids = list(err.detail.erasure_ids);
  const released = list(err.detail.released);
  const done: string[] = [];
  if (ids.length > 0) done.push(`completed ${ids.length > 1 ? "erasures" : "erasure"} ${ids.join(", ")}`);
  if (released.length > 0) done.push(`released ${released.join(", ")}`);
  return done.length > 0 ? `Before it stopped, the removal ${done.join(" and ")}.` : null;
}

/** Whether `subject` may name a person person.remove takes: no service account, end user,
 *  group, agent, operator, `everyone` or `public`. */
export function isPerson(subject: string): boolean {
  const s = subject.trim().toLowerCase();
  return !NO_PERSON_NAMES.includes(s) && !NO_PERSON_PREFIXES.some((p) => s.startsWith(p));
}

function Names({ names }: { names: string[] }) {
  return (
    <ul className="list-disc pl-5">
      {names.map((n) => (
        <li key={n} className="font-mono text-xs">
          {n}
        </li>
      ))}
    </ul>
  );
}

/** Asks for `subject`'s removal from `org` once their name is typed, with the namespaces it
 *  erases listed first. */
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
  const [plan, setPlan] = useState<PersonRemoved | null>(null);
  const [typed, setTyped] = useState("");
  const [eraseRows, setEraseRows] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [finished, setFinished] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setPlan(null);
    setError(null);
    previewRemoval(org, subject).then(
      (p) => live && setPlan(p),
      // A dry run changes nothing, so its 5xx is worded as a read's.
      (e) => live && setError(humanizeError(e, { read: true })),
    );
    return () => {
      live = false;
    };
  }, [org, subject]);
  const ready = plan !== null && typed === subject && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    setFinished(null);
    try {
      onRemoved(await removePerson(org, subject, eraseRows));
    } catch (e) {
      // A resend repeats each step harmlessly, so the removal's own 503s show the server's
      // words alone; any other failure, such as a store's 503 from a step they do not name,
      // keeps its lead-in and tail.
      const unfinished = e instanceof ApiError && UNFINISHED_REASONS.has(String(e.detail.reason));
      setError(unfinished ? refusalLine(e) : humanizeError(e));
      setFinished(finishedLine(e));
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
        <div className="space-y-4 text-sm">
          <p className="text-text-muted leading-relaxed">
            Their sessions and tokens in {org} stop working, with the tokens they made and their connected accounts.
            Every grant they hold is revoked and their org admin role removed. What they wrote into shared namespaces
            stays. The last org admin of {org} can't be removed. This cannot be undone.
          </p>
          {plan === null ? (
            !error && <p className="text-text-muted">Reading what the removal erases…</p>
          ) : (
            <>
              {plan.erased_namespaces.length > 0 ? (
                <div>
                  <p>These namespaces of theirs are erased, and their account released:</p>
                  <Names names={plan.erased_namespaces} />
                </div>
              ) : (
                <p>They hold no namespace of their own, so nothing of theirs is erased.</p>
              )}
              {plan.shared_owned.length > 0 && (
                <div>
                  <p>These shared namespaces they own stay, with their name as owner:</p>
                  <Names names={plan.shared_owned} />
                </div>
              )}
            </>
          )}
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
          {error && (
            <Alert
              role="alert"
              state="danger"
              text={
                finished ? (
                  <>
                    {error}
                    <br />
                    {finished}
                  </>
                ) : (
                  error
                )
              }
            />
          )}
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

/** What a removal did: the namespaces it erased and released, its erasures, each completed,
 *  to read on the Erasures page, and the shared namespaces that hold what the person wrote
 *  there or that they own. */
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
        {removed.erased_namespaces.length > 0 ? (
          <div>
            <p>Erased and released:</p>
            <Names names={removed.erased_namespaces} />
          </div>
        ) : (
          <p>They held no namespace of their own, so none was erased.</p>
        )}
        {removed.erasure_ids.length > 0 && (
          <div>
            <p>Erasures, each with its receipt on the Erasures page:</p>
            <ul className="list-disc pl-5">
              {removed.erasure_ids.map((id) => (
                <li key={id}>
                  <span className="font-mono text-xs">{id}</span>: completed
                </li>
              ))}
            </ul>
          </div>
        )}
        {removed.shared_owned.length > 0 && (
          <div>
            <p>Shared namespaces they still own, which stay the org's; give each another owner on its page:</p>
            <Names names={removed.shared_owned} />
          </div>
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
