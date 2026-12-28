import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { CodeId } from "../../api";
import { type CodeRepoChange, type CodeRepoSettings, updateCodeRepo } from "../../api/code";
import { ChoiceGroup } from "../../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { writeWarning } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";

export type Editable = "access_token_stored" | "depends_on" | "forge" | "org_readable";
type Forge = Extract<CodeRepoChange, { forge: string }>["forge"];

// The server accepts Forgejo only for an owner/repository path. Status omits the
// login from both SSH forms, including host:owner/repository.
function forgejoPath(remote: string) {
  const path = remote.includes("://") ? remote.replace(/^\w+:\/\/[^/]+\//, "") : remote.split(":")[1];
  return path?.split("/").filter(Boolean).length === 2;
}

export function RepositorySettingEditor({
  id,
  settings,
  field,
  name,
  timing,
  onClose,
  onSaved,
}: {
  id: CodeId;
  settings: CodeRepoSettings;
  field: Editable;
  name: string;
  timing: string;
  onClose: () => void;
  onSaved: (result: Awaited<ReturnType<typeof updateCodeRepo>>) => void;
}) {
  const [token, setToken] = useState("");
  const [dependencies, setDependencies] = useState(settings.depends_on.join(", "));
  const [replace, setReplace] = useState(false);
  const [orgReadable, setOrgReadable] = useState(settings.org_readable);
  const [forge, setForge] = useState<Forge>(
    settings.forge === "git" || settings.forge === "forgejo" ? settings.forge : "",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  function change(): CodeRepoChange | null {
    switch (field) {
      case "access_token_stored":
        return token.trim() ? { access_token: token.trim() } : null;
      case "depends_on": {
        // A confirmed replacement can clear hidden names even when the visible list is unchanged.
        if (!replace) return null;
        const names = dependencies
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        return { depends_on: [...new Set(names)] };
      }
      case "forge":
        return forge !== settings.forge ? { forge } : null;
      case "org_readable":
        return orgReadable !== settings.org_readable ? { org_readable: orgReadable } : null;
    }
  }

  const save = async () => {
    const patch = change();
    if (!patch || busy) return;
    setBusy(true);
    setError("");
    setToken("");
    try {
      onSaved(await updateCodeRepo(id, patch));
    } catch (e) {
      // A remote's refusal could quote the credential. Never render its message.
      setError(
        field === "access_token_stored"
          ? writeWarning(e) || "Couldn’t save the token. Check that it can read this branch and enter it again."
          : humanizeError(e),
      );
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
      closeDisabled={busy}
      title={`Change ${name}`}
      description={`${id.org} / ${id.namespace} · ${settings.branch} · ${timing}`}
      className="max-w-[520px] w-full"
    >
      {field === "access_token_stored" && (
        <>
          <p id="repository-token-hint" className="mb-3 text-sm text-text-muted wrap-anywhere">
            Loom checks the new token against {settings.remote} before storing it encrypted.
          </p>
          <PasswordField
            id="repository-new-token"
            aria-describedby="repository-token-hint"
            label="New access token"
            autoComplete="off"
            value={token}
            onChange={setToken}
            disabled={busy}
          />
        </>
      )}
      {field === "depends_on" && (
        <div className="space-y-3">
          <TextField
            id="repository-dependencies"
            aria-describedby="repository-dependencies-hint"
            label="Namespaces, separated by commas"
            value={dependencies}
            onChange={(v) => {
              setDependencies(v);
              setReplace(false);
            }}
            disabled={busy}
          />
          <p id="repository-dependencies-hint" className="text-sm text-text-muted">
            Only namespaces you can read are shown. Leave the field empty to clear all dependencies.
          </p>
          <Checkbox
            label="Replace the entire list, including any dependencies I can’t see"
            checked={replace}
            onCheckedChange={(v) => setReplace(v === true)}
            disabled={busy}
          />
        </div>
      )}
      {field === "org_readable" && (
        <>
          <Checkbox
            label="Let every member of the org read this branch"
            aria-describedby="repository-reading-hint"
            checked={orgReadable}
            onCheckedChange={(v) => setOrgReadable(v === true)}
            disabled={busy}
          />
          <p id="repository-reading-hint" className="mt-2 text-sm text-text-muted">
            On the trunk, this also opens branches that inherit access from it to the whole org. Turning this off keeps
            existing grants and inherited access.
          </p>
        </>
      )}
      {field === "forge" && (
        <ChoiceGroup<Forge>
          label="Pull request source"
          value={forge}
          onChange={setForge}
          disabled={busy}
          options={[
            { value: "", label: "Chosen by the host" },
            ...(settings.indexer === "local" ? [{ value: "git" as const, label: "Git history" }] : []),
            ...(forgejoPath(settings.remote)
              ? [
                  {
                    value: "forgejo" as const,
                    label: "Forgejo",
                    hint: "Requires a Forgejo remote with an owner and repository name.",
                  },
                ]
              : []),
          ]}
        />
      )}
      {error && (
        <p role="alert" className="mt-3 text-sm text-danger">
          {error}
        </p>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button type="primary" htmlType="button" onClick={save} loading={busy} disabled={!change()}>
          Save
        </Button>
      </ModalFooter>
    </Modal>
  );
}
