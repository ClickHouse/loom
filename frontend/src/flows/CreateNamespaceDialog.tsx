import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { setSavedNamespace } from "../api";
import { forgetShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, fieldError } from "../components/ui";
import { humanizeError } from "../lib/errorWords";
import {
  createNamespace,
  PROTECT_LATER,
  setsProtection,
  existedLine,
  takenLine,
  useNameTaken,
} from "../lib/memoryProtection";
import { isOwnPlace, NAMESPACE_NAME } from "../lib/namespace";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  onCreated?: (namespace: string) => void;
  /** Where the focus goes as the dialog closes; unset, back to the control that opened it. */
  onCloseAutoFocus?: (e: Event) => void;
}

/**
 * The create-namespace dialog of the namespace picker and of Namespaces in your org.
 *
 * Anyone authenticated can create a namespace (`namespace.register` is
 * VIEWER-gated and makes the caller admin of a new name). Visibility defaults
 * to private — public is the deliberate choice for team scratchpads.
 *
 * The name is read first: one the read answers a namespace for, deleted or not, is not
 * written, and the dialog stays open with the reason on the name field. After a register the
 * SPA switches identity to the namespace, so the user lands in it.
 */
export function CreateNamespaceDialog({ open, onOpenChange, onCreated, onCloseAutoFocus }: Props) {
  const identity = useStore((s) => s.identity);
  const whoami = useStore((s) => s.whoami);
  const setIdentity = useStore((s) => s.setIdentity);

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [visibility, setVisibility] = useState<"private" | "public">("private");
  // Only meaningful when visibility=public. When true, viewer self-
  // joins ALSO go pending (writer/admin already always do). Used for
  // sensitive public namespaces where even read-access needs admin
  // sign-off.
  const [requiresApproval, setRequiresApproval] = useState(false);
  // Whether only people may change what a person pins or verifies there. Offered to a person
  // alone: the server takes the rule from nobody else.
  const person = setsProtection(whoami);
  const [protect, setProtect] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Why the typed name is not created: a namespace is stored under it. "" once the name changes.
  const {
    taken: nameTaken,
    setTaken: setNameTaken,
    field: nameField,
    read: readName,
    forget: forgetName,
  } = useNameTaken();

  const reset = () => {
    setName("");
    setDescription("");
    setVisibility("private");
    setRequiresApproval(false);
    setProtect(true);
    setBusy(false);
    setError(null);
    forgetName();
  };

  // Namespaces are lowercase + kebab-case by convention; reject obviously
  // malformed input before round-tripping to the server.
  const trimmed = name.trim();
  const nameValid = NAMESPACE_NAME.test(trimmed);
  const canSubmit = nameValid && !busy;

  const onSubmit = async () => {
    if (!canSubmit || !identity) return;
    setBusy(true);
    setError(null);
    setNameTaken("");
    // Whether only the read of the name was sent: its failure cannot have saved anything.
    let read = true;
    try {
      const place = { org: identity.org, namespace: trimmed };
      // A register of a stored name would write that namespace's settings.
      const stored = await readName(place);
      // The dialog was reset or the name edited during the read: nobody waits for this create.
      if (stored === "dropped") return;
      if (stored) {
        setNameTaken(takenLine(trimmed, stored));
        setBusy(false);
        return;
      }
      read = false;
      const fields = {
        owner_email: whoami?.subject || "",
        description: description.trim(),
        visibility,
        requires_approval: visibility === "public" ? requiresApproval : false,
      };
      const made = await createNamespace(place, fields, person && protect);
      const did = made.existed ? existedLine(trimmed) : `Created ${trimmed}`;
      if (!made.ruleKept) toast(`${did}. ${PROTECT_LATER}`, "info", { stays: true });
      // A name registered since the read, or one the server refused to read and lets the caller
      // update: its settings were written, which stays until read.
      else if (made.existed) toast(did, "info", { stays: true });
      else toast(did, "ok");
      // Switch to the namespace, created or not, and read list_mine afresh wherever it is
      // shown next (the picker, Namespaces in your org): it holds a new name's admin grant.
      setIdentity({ ...identity, namespace: trimmed });
      setSavedNamespace(trimmed);
      forgetShared(`mine:${identity.org}`);
      onCreated?.(trimmed);
      reset();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e, { read }));
      setBusy(false);
    }
  };

  const close = (v: boolean) => {
    if (!v) reset();
    onOpenChange(v);
  };

  return (
    <Modal
      open={open}
      onOpenChange={close}
      title="Create namespace"
      className="w-full max-w-[520px]"
      onCloseAutoFocus={onCloseAutoFocus}
    >
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void onSubmit();
        }}
      >
        <TextField
          ref={nameField}
          id="create-ns-name"
          label="Name (lowercase, kebab-case)"
          value={name}
          onChange={(value) => {
            setName(value);
            // A read in flight is of the name as it was: its create ends, and the button is free.
            if (forgetName()) setBusy(false);
          }}
          placeholder="my-team"
          autoFocus
          {...fieldError(
            "create-ns-name-error",
            (trimmed &&
              !nameValid &&
              "Use lowercase letters, digits, and dashes only. Start with a letter or digit.") ||
              // Said at once: Enter in the field leaves the focus where it is, on the field.
              (nameTaken && <span role="alert">{nameTaken}</span>),
          )}
        />
        <TextField
          id="create-ns-description"
          label="Description (optional)"
          value={description}
          onChange={setDescription}
          placeholder="e.g. ClickHouse kernel team shared memory"
        />
        <ChoiceGroup
          label="Visibility"
          value={visibility}
          onChange={setVisibility}
          options={[
            {
              value: "private",
              label: "Private",
              hint: "You, people you grant and the organisation's admins. Default.",
            },
            { value: "public", label: "Public", hint: "Anyone in the org can browse + join. For team scratchpads." },
          ]}
        />
        {visibility === "public" && (
          <div>
            <Checkbox
              label="Require approval for read-only (viewer) joins too"
              aria-describedby="create-ns-approval-hint"
              checked={requiresApproval}
              onCheckedChange={(x) => setRequiresApproval(x === true)}
            />
            <p id="create-ns-approval-hint" className="mt-1 text-xs text-text-muted">
              Writer and admin joins always need approval. Turn this on if even viewers should be reviewed first.
            </p>
          </div>
        )}
        {nameValid && !isOwnPlace(trimmed, whoami?.subject) && (
          <p className="text-xs text-text-muted">
            Curator checks shared memory for issues daily by default. It calls no model and leaves proposals for review.
            Change this in Team settings.
          </p>
        )}
        {person && (
          <Checkbox
            label="Only people can change pinned and verified memories"
            checked={protect}
            onCheckedChange={(x) => setProtect(x === true)}
          />
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => close(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" iconLeft="plus" disabled={!canSubmit} loading={busy}>
            Create
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
