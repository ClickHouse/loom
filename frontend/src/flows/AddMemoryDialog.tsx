import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { memoryKeyError } from "./memoryKeyError";
import { useSharedWriteRule } from "./useSharedWriteRule";
import { getMemory, setMemory, storedToken, type Identity } from "../api";
import { memoryReadLimits } from "../lib/readScope";
import { sharedTagVocabulary } from "../lib/tagVocabulary";
import { DASHBOARD_AGENT } from "../lib/format";
import { humanizeError, isRolloutIncomplete, toastCommitted } from "../lib/errorWords";
import { ApiError, isPublicationPending } from "../lib/errors";
import { isOwnPlace } from "../lib/namespace";
import { privateSwitch } from "../lib/privateNotes";
import { useStore } from "../lib/state";
import { toastErrorLine, toastWithId } from "../components/Toast";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { withCode } from "../components/ui/withCode";
import { Alert, fieldError } from "../components/ui";
import {
  confirmMemoryWrite,
  holdReceiptNavigation,
  openProposals,
  proposalRefusal,
  proposalSent,
} from "./confirmMemoryWrite";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  identity: Identity;
  onAdded: () => void;
  /** Why the caller cannot add, when known: the page closes the dialog when it appears, and
   *  submit guards the render before it does. */
  reason?: string | null;
}

// "Never" leaves ttl_seconds unset → no `expires_at`; lives until deleted.
const EXPIRY_OPTIONS: Array<{ label: string; ttlSeconds: number | null }> = [
  { label: "Never", ttlSeconds: null },
  { label: "1 hour", ttlSeconds: 60 * 60 },
  { label: "1 day", ttlSeconds: 24 * 60 * 60 },
  { label: "1 week", ttlSeconds: 7 * 24 * 60 * 60 },
  { label: "30 days", ttlSeconds: 30 * 24 * 60 * 60 },
  { label: "90 days", ttlSeconds: 90 * 24 * 60 * 60 },
  { label: "1 year", ttlSeconds: 365 * 24 * 60 * 60 },
];

// What the server's refusal of a private save ends with: a step for an agent, not for the person.
const FOR_AGENTS = " Do not save it to the team instead; tell the user.";

const NOT_CONFIRMED = "Loom saved the note but did not confirm that it is private.";
const UNCONFIRMED = `${NOT_CONFIRMED} Open it and check for the Private badge.`;
const hiddenByTeam = (team: string, key: string) =>
  `${NOT_CONFIRMED} ${team} holds another memory under ${key}: look on the Memories page for yours, with the Private badge. It can take a moment to appear there.`;

const exposedLine = (namespace: string) =>
  `This note was not kept private. It is in ${namespace}, and everyone who can read ${namespace} can read it. Open it to delete it.`;

/** The line for a failed save. A private note that was refused has the server's own words,
 *  which name what is missing and the step (commands in backticks). */
function failureLine(e: unknown): string {
  const said = e instanceof ApiError && !isRolloutIncomplete(e) ? e.serverMessage : "";
  return said.endsWith(FOR_AGENTS) ? said.slice(0, -FOR_AGENTS.length) : humanizeError(e);
}

export function AddMemoryDialog({ open, onOpenChange, identity, onAdded, reason = null }: Props) {
  // A link to an earlier proposal can change the namespace for this draft.
  useLayoutEffect(() => (open ? holdReceiptNavigation() : undefined), [open]);
  const [memoryKey, setMemoryKey] = useState("");
  const [value, setValue] = useState("");
  const [tagsInput, setTagsInput] = useState("");
  const [expiryIdx, setExpiryIdx] = useState(0);
  const [isPrivate, setIsPrivate] = useState(false);
  const whoami = useStore((s) => s.whoami);
  const canBePrivate = privateSwitch(whoami, identity.namespace);
  const own = isOwnPlace(identity.namespace, whoami?.subject);
  const { readScope } = memoryReadLimits(storedToken(), whoami);
  const teamWrite = !own && !readScope;
  const rule = useSharedWriteRule(identity.org, open && teamWrite ? identity.namespace : "");
  const [askForReview, setAskForReview] = useState(false);
  const shared = teamWrite && !isPrivate;
  const proposed = shared && (rule === "review" || askForReview);
  const inspect = useStore((s) => s.inspect);
  // Where a note saved as private is when the server did not keep it private.
  const [exposedIn, setExposedIn] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Namespace tags, surfaced as datalist suggestions on the tag input.
  const [existingTags, setExistingTags] = useState<string[]>([]);
  useEffect(() => {
    if (!open) return;
    sharedTagVocabulary(identity)
      .then(setExistingTags)
      .catch(() => setExistingTags([]));
  }, [open, identity.org, identity.namespace]);
  // Moves whenever the dialog closes, by its own buttons or by the page: the answer of a save
  // sent before that is said in a toast, and changes nothing in the dialog.
  const closings = useRef(0);
  useEffect(
    () => () => {
      closings.current += 1;
      setBusy(false);
    },
    [open],
  );

  const reset = () => {
    setMemoryKey("");
    setValue("");
    setTagsInput("");
    setExpiryIdx(0);
    setIsPrivate(false);
    setAskForReview(false);
    setExposedIn(null);
    setError(null);
    setBusy(false);
  };

  const close = (v: boolean) => {
    if (!v) reset();
    onOpenChange(v);
  };

  const keyError = memoryKeyError(memoryKey);

  // A switch that turned unavailable while it was on sends nothing: the note would be the team's.
  const canSubmit =
    memoryKey.trim() !== "" &&
    value.trim() !== "" &&
    !keyError &&
    !busy &&
    (!isPrivate || canBePrivate.available) &&
    (!shared || rule !== "checking");

  const onSubmit = async () => {
    if (!canSubmit || reason) return;
    setBusy(true);
    setError(null);
    const key = memoryKey.trim();
    const text = value.trim();
    // Attribute to `loom-ui`, not the picker (which is "view as", not the
    // writer) — Conflicts/Audit/Spending key off `agent`.
    const writer = { ...identity, agent: DASHBOARD_AGENT };
    const sentAt = closings.current;
    const closed = () => closings.current !== sentAt;
    const openIn = (namespace: string) => ({
      label: "Open",
      run: () => inspect(key, { agent: DASHBOARD_AGENT, namespace }),
    });
    const showExposed = (namespace = "") => {
      const where = namespace || identity.namespace;
      onAdded();
      if (closed()) {
        toastWithId(`${key}: ${exposedLine(where)}`, "error", null, { action: openIn(where) });
        return;
      }
      setExposedIn(where);
      setBusy(false);
    };
    const tags = tagsInput
      .split(",")
      .map((t) => t.trim())
      .filter((t) => t.length > 0);
    try {
      const saved = await setMemory(writer, key, text, {
        memoryType: "semantic",
        tags,
        ttlSeconds: EXPIRY_OPTIONS[expiryIdx].ttlSeconds,
        private: isPrivate,
        ...(proposed && { proposed: true }),
      });
      if (isPrivate && saved.private !== true) return showExposed(saved.namespace);
      // The answer says who reads the note: two sentences or three, with the time to read them.
      if (isPrivate) toastWithId([saved.next, saved.recorded_conversation_note].filter(Boolean).join(" "), "ok", null);
      else
        confirmMemoryWrite(
          identity.org,
          saved.namespace || identity.namespace,
          key,
          saved,
          proposed ? "propose" : "add",
        );
    } catch (e) {
      // Added, with only lists and search behind: the dialog closes as after a success, so
      // it is not sent again.
      if (!isPublicationPending(e)) {
        const reason = proposed ? proposalRefusal(e, identity.namespace, key) : failureLine(e);
        if (closed()) {
          toastErrorLine(`${key}: ${reason}`, e);
          return;
        }
        setError(reason);
        setBusy(false);
        return;
      }
      if (proposed)
        toastCommitted(e, proposalSent(identity.namespace), {
          action: openProposals(identity.org, identity.namespace, key),
        });
      else if (!isPrivate || own) toastCommitted(e);
      else {
        // This error does not say where the note is, and a server a release behind saves it to
        // the team. Another text under the key is another memory, and one of the team's hides
        // the note from a read by key.
        const row = await getMemory(writer, key).catch(() => null);
        const ofTeam = row?.found && !row.private;
        const same = row?.found && row.value === text;
        if (ofTeam && same) return showExposed(row.namespace);
        if (same) toastCommitted(e);
        else if (ofTeam) toastCommitted(e, hiddenByTeam(identity.namespace, key));
        else toastCommitted(e, UNCONFIRMED, { action: openIn(identity.namespace) });
      }
    }
    onAdded();
    if (!closed()) close(false);
  };

  if (exposedIn !== null) {
    return (
      <Modal
        open={open}
        onOpenChange={close}
        title="Add memory"
        className="w-full max-w-[560px]"
        onPointerDownOutside={(e) => e.preventDefault()}
      >
        <Alert role="alert" state="danger" text={exposedLine(exposedIn)} />
        <ModalFooter>
          <Button
            type="primary"
            htmlType="button"
            onClick={() => {
              close(false);
              inspect(memoryKey.trim(), { agent: DASHBOARD_AGENT, namespace: exposedIn });
            }}
          >
            Open
          </Button>
        </ModalFooter>
      </Modal>
    );
  }

  return (
    <Modal open={open} onOpenChange={close} title="Add memory" className="w-full max-w-[560px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void onSubmit();
        }}
      >
        <div className="space-y-4">
          <TextField
            id="add-memory-key"
            label="Key"
            value={memoryKey}
            onChange={setMemoryKey}
            placeholder="billing/howto/check-retries"
            {...fieldError("add-memory-key-error", keyError)}
            autoFocus
          />
          <TextAreaField
            id="add-memory-value"
            label="Value"
            value={value}
            onChange={setValue}
            placeholder="Check the failed jobs list before retrying an invoice."
            rows={4}
          />
          <div>
            <Switch
              label="Private"
              checked={isPrivate}
              onCheckedChange={(on) => setIsPrivate(on === true)}
              // One that is on can be turned off, which saves the memory to the team.
              disabled={!canBePrivate.available && !isPrivate}
              aria-describedby="add-memory-private-help"
            />
            <p id="add-memory-private-help" className="mt-1 mb-0 text-xs text-text-muted">
              {withCode(canBePrivate.line)}
            </p>
          </div>
          {readScope && !own && !isPrivate && (
            <p className="m-0 text-xs text-text-muted">
              This token limits writes in {identity.namespace} to{" "}
              {readScope === "own_session" ? "one session" : "one user"}. People with access to those records can read
              this memory.
            </p>
          )}
          {shared && (
            <div>
              {rule !== "review" && rule !== "checking" && (
                <Switch
                  label="Request review"
                  checked={askForReview}
                  onCheckedChange={(on) => setAskForReview(on === true)}
                  aria-describedby="add-memory-review-help"
                />
              )}
              <p id="add-memory-review-help" className="mt-1 mb-0 text-xs text-text-muted" aria-live="polite">
                {rule === "checking"
                  ? "Checking review settings…"
                  : proposed
                    ? `An admin of ${identity.namespace} must accept this proposal before agents recall it. Teammates can read it during review.`
                    : rule === "direct"
                      ? `Adds this memory to ${identity.namespace} without waiting for review.`
                      : "The review settings are unavailable. This namespace may require admin approval."}
              </p>
            </div>
          )}
          <TextField
            id="add-memory-tags"
            label="Tags (comma-separated, optional)"
            value={tagsInput}
            onChange={setTagsInput}
            placeholder="billing, invoices"
            list="loom-existing-tags"
          />
          {existingTags.length > 0 && (
            <datalist id="loom-existing-tags">
              {existingTags.map((t) => (
                <option key={t} value={t} />
              ))}
            </datalist>
          )}
          <Select
            id="add-memory-expiry"
            label="Expires (auto-delete after)"
            value={String(expiryIdx)}
            onSelect={(v) => setExpiryIdx(Number.parseInt(v, 10))}
          >
            {EXPIRY_OPTIONS.map((opt, i) => (
              <Select.Item key={opt.label} value={String(i)}>
                {opt.label}
              </Select.Item>
            ))}
          </Select>
          {error && <Alert role="alert" state="danger" text={withCode(error)} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => close(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={!canSubmit} loading={busy}>
            {proposed ? "Submit proposal" : "Add memory"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
