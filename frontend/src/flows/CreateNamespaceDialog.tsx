import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextField } from "@clickhouse/click-ui/TextField";
import { setSavedNamespace } from "../api";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, fieldError } from "../components/ui";
import { humanizeError } from "../lib/errorWords";
import { createNamespace, PROTECT_LATER, setsProtection } from "../lib/memoryProtection";
import { existedLine, NAMESPACE_NAME } from "../lib/namespace";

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
 * VIEWER-gated and makes the caller admin of a new name; on a name a first write
 * registered, its owner completes the registration and gains no role). Visibility defaults
 * to private — public is the deliberate choice for team scratchpads.
 *
 * After the call the SPA switches identity to the namespace, created or not, so the
 * user lands in it.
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

  const reset = () => {
    setName("");
    setDescription("");
    setVisibility("private");
    setRequiresApproval(false);
    setProtect(true);
    setBusy(false);
    setError(null);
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
    try {
      const place = { org: identity.org, namespace: trimmed };
      const fields = {
        owner_email: whoami?.subject || "",
        description: description.trim(),
        visibility,
        requires_approval: visibility === "public" ? requiresApproval : false,
      };
      const made = await createNamespace(place, fields, person && protect);
      const did = made.existed ? existedLine(trimmed) : `Created ${trimmed}`;
      if (!made.ruleKept) toast(`${did}. ${PROTECT_LATER}`, "info", { stays: true });
      // A change of a namespace's settings the person did not ask for by name stays until read.
      else if (made.existed) toast(did, "info", { stays: true });
      else toast(did, "ok");
      // Switch to the namespace, created or not, and read list_mine afresh wherever it is
      // shown next (the picker, Namespaces in your org): it holds a new name's admin grant.
      setIdentity({ ...identity, namespace: trimmed });
      setSavedNamespace(trimmed);
      invalidateShared("mine:");
      onCreated?.(trimmed);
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
          id="create-ns-name"
          label="Name (lowercase, kebab-case)"
          value={name}
          onChange={setName}
          placeholder="my-team"
          autoFocus
          {...fieldError(
            "create-ns-name-error",
            trimmed && !nameValid && "Use lowercase letters, digits, and dashes only. Start with a letter or digit.",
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
