/**
 * A github source's fields: its App credential and its repositories on the add form; the
 * options every repository added takes (pull requests, ignore lists) on the add form and in
 * Edit items; and each held repository's pull request switch and ignore lists in Edit items.
 */
import { useId, useRef } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Summary } from "../../components/ui/Summary";
import {
  GITHUB_INSTALLATION_HELP,
  pullsOffLine,
  pullsStatusLine,
  type IgnoreLists,
  type KnowledgeSourceRepositoryState,
  type RepositoryOptions,
  type SetField,
  type SourceForm,
} from "../../lib/knowledgeSources";
import type { KindFieldsProps } from "./index";

/** A github repository's switch for its pull requests, in the add and edit forms. */
export const PULLS_LABEL = "Pull requests";
export const PULLS_HELP =
  "Also read each repository's pull requests, with their reviews and comments. The GitHub App installation needs the Pull requests: read permission.";

const READ_KEY_FILE = "Read the key from a file";

/** A github source's App: its id, the installation's id and its private key, pasted into
 *  a password field or read from a file, which the add sends as one JSON credential. */
export function GithubCredentialFields({ form, set }: { form: SourceForm; set: SetField }) {
  const keyFile = useRef<HTMLInputElement>(null);
  const readKey = async (picked: File | undefined) => {
    if (picked) set("credential", await picked.text());
  };
  return (
    <>
      <TextField
        label="App ID (or client ID)"
        autoComplete="off"
        value={form.githubAppId}
        onChange={(v) => set("githubAppId", v)}
      />
      <TextField
        label="Installation ID"
        autoComplete="off"
        value={form.githubInstallationId}
        onChange={(v) => set("githubInstallationId", v)}
      />
      <PasswordField
        label="App private key (PEM; stored encrypted, never shown again)"
        value={form.credential}
        autoComplete="new-password"
        onChange={(v) => set("credential", v)}
      />
      <div>
        <Button type="secondary" htmlType="button" iconLeft="upload" onClick={() => keyFile.current?.click()}>
          {READ_KEY_FILE}
        </Button>
        <input
          ref={keyFile}
          type="file"
          accept=".pem"
          className="sr-only"
          aria-label={READ_KEY_FILE}
          tabIndex={-1}
          onChange={(e) => void readKey(e.target.files?.[0])}
        />
      </div>
      <p className="text-xs text-text-muted">{GITHUB_INSTALLATION_HELP}</p>
    </>
  );
}

/** A github source's repositories. */
export function GithubItemsFields({ form, set }: KindFieldsProps) {
  return (
    <TextAreaField
      id="ksrc-repositories"
      label="Repositories (owner/name or repository links, one per line)"
      rows={3}
      className="font-mono"
      value={form.repositories}
      onChange={(v) => set("repositories", v)}
    />
  );
}

/** What every repository a github form adds takes: its pull requests, and the ignore lists
 *  in a collapsed Filters part. A new source's repositories take it on the add form, and the
 *  repositories Edit items adds take it there. */
export function GithubOptionsFields({
  form,
  set,
}: {
  form: RepositoryOptions;
  set: (key: keyof RepositoryOptions, value: boolean | string) => void;
}) {
  const helpId = useId();
  return (
    <>
      <div>
        <Switch
          label={PULLS_LABEL}
          checked={form.pulls}
          onCheckedChange={(on) => set("pulls", on === true)}
          aria-describedby={helpId}
        />
        <p id={helpId} className="mt-1 text-xs text-text-muted">
          {PULLS_HELP}
        </p>
      </div>
      <GithubFilters lists={form} onChange={set} />
    </>
  );
}

/** A github repository's ignore lists in a collapsed Filters part: those every repository
 *  added takes, or, `of` a held repository, its own. */
export function GithubFilters({
  of,
  lists,
  onChange,
}: {
  of?: string;
  lists: IgnoreLists;
  onChange: (key: keyof IgnoreLists, value: string) => void;
}) {
  return (
    <details className="rounded-lg border border-border">
      <Summary className="px-3 py-2.5 text-sm">{of ? `Filters of ${of}` : "Filters"}</Summary>
      <fieldset className="space-y-3 px-3 pb-3">
        <legend className="text-sm">Leave out, in {of ?? "every repository added"} (comma-separated)</legend>
        <TextField
          label="Issues with these labels"
          autoComplete="off"
          value={lists.ignoreLabels}
          onChange={(v) => onChange("ignoreLabels", v)}
        />
        <TextField
          label="Issues opened by these logins"
          autoComplete="off"
          value={lists.ignoreIssueAuthors}
          onChange={(v) => onChange("ignoreIssueAuthors", v)}
        />
        <TextField
          label="Comments by these logins"
          autoComplete="off"
          value={lists.ignoreCommentAuthors}
          onChange={(v) => onChange("ignoreCommentAuthors", v)}
        />
      </fieldset>
    </details>
  );
}

/** A held github repository's pull request switch: under it, what turning it off removes,
 *  or how the reading of the pull requests the server holds on stands. */
export function PullsSwitch({
  id,
  index,
  on,
  stored,
  state,
  onSwitch,
}: {
  id: string;
  index: number;
  on: boolean;
  stored: boolean;
  state: KnowledgeSourceRepositoryState | undefined;
  onSwitch: (on: boolean) => void;
}) {
  const n = state?.pull_documents ?? 0;
  const note = stored && !on ? (n > 0 ? pullsOffLine(id, n) : "") : stored && on ? pullsStatusLine(state) : "";
  const noteId = `source-pulls-${index}`;
  return (
    <div className="ml-6">
      <Switch
        label={`${PULLS_LABEL} of ${id}`}
        checked={on}
        onCheckedChange={(v) => onSwitch(v === true)}
        aria-describedby={note ? noteId : undefined}
      />
      {note && (
        <p id={noteId} className="mt-1 text-xs text-text-muted">
          {note}
        </p>
      )}
    </div>
  );
}
