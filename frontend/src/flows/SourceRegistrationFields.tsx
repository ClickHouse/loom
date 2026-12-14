import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { CodeRepoSummary } from "../api/code";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { needsMaintainer, PAGE_OP_MIN_ROLE } from "../lib/callReason";
import { docsText } from "../lib/docsText";
import {
  accessRuleWords,
  ASSIGN_WORDS,
  credentialLabel,
  INCLUDE_OPTIONS,
  KIND_OPTIONS,
  MAX_GDRIVE_ITEMS,
  MINE_DECISIONS_HELP,
  MINE_DECISIONS_LABEL,
  toggleInclude,
  type PlaceNoun,
  type SourceForm,
} from "../lib/knowledgeSources";
import { needsRole } from "../lib/namespaceRole";
import { NO_REPO, repoValue } from "../lib/readableRepos";
import type { SourceDestination } from "./KnowledgeSourceDialog";
import { SourceAccountField, type useSourceAccount } from "./SourceAccountField";

export type SetField = <K extends keyof SourceForm>(key: K, value: SourceForm[K]) => void;

function SourceIncludes({ form, set }: { form: SourceForm; set: SetField }) {
  return (
    <fieldset>
      <legend className="mb-1.5 block text-xs font-medium text-text-muted">File kinds to pull</legend>
      <div className="flex flex-wrap gap-4">
        {INCLUDE_OPTIONS.map((o) => (
          <Checkbox
            key={o.value}
            label={o.label}
            checked={form.include.includes(o.value)}
            onCheckedChange={() => set("include", toggleInclude(form.include, o.value))}
          />
        ))}
      </div>
    </fieldset>
  );
}

/** The chosen kind's ids and filters, as the server's config for that kind takes them. */
function SourceFields({ form, set }: { form: SourceForm; set: SetField }) {
  switch (form.kind) {
    case "gdrive":
      return (
        <>
          <TextAreaField
            id="ksrc-folders"
            label="Folders (ids or folder links, one per line)"
            rows={3}
            className="font-mono"
            value={form.folders}
            onChange={(v) => set("folders", v)}
          />
          <SourceIncludes form={form} set={set} />
        </>
      );
    case "linear":
      return (
        <TextAreaField
          id="ksrc-projects"
          label="Projects (project ids, UUIDs, one per line)"
          rows={3}
          className="font-mono"
          value={form.projects}
          onChange={(v) => set("projects", v)}
        />
      );
    case "notion":
      return (
        <>
          <TextAreaField
            id="ksrc-pages"
            label="Pages (ids or page links, one per line)"
            rows={2}
            className="font-mono"
            value={form.pages}
            onChange={(v) => set("pages", v)}
          />
          <TextAreaField
            id="ksrc-databases"
            label="Databases (ids or database links, one per line; 20 pages and databases in all)"
            rows={2}
            className="font-mono"
            value={form.databases}
            onChange={(v) => set("databases", v)}
          />
        </>
      );
    case "recording":
      return (
        <TextAreaField
          id="ksrc-meetings"
          label="Meetings (meeting ids, one per line)"
          rows={3}
          className="font-mono"
          value={form.meetings}
          onChange={(v) => set("meetings", v)}
        />
      );
  }
}

/** The repository a shared source's documents describe: each document it writes is tagged
 *  with it, so the names it writes as code become anchors there. */
function SourceRepository({
  form,
  set,
  repos,
}: {
  form: SourceForm;
  set: SetField;
  repos: readonly CodeRepoSummary[];
}) {
  return (
    <div>
      <Select
        label={docsText("ui.source.repo")}
        value={form.repo || NO_REPO}
        onSelect={(v) => set("repo", v === NO_REPO ? "" : v)}
        options={[
          { value: NO_REPO, label: docsText("ui.settings.none") },
          ...repos.map((r) => ({ value: repoValue(r), label: r.repo })),
        ]}
        aria-describedby="ksrc-repo-help"
      />
      <p id="ksrc-repo-help" className="mt-1 text-xs text-text-muted">
        {docsText("ui.source.repo_hint")}
      </p>
    </div>
  );
}

export function SourceRegistrationFields({
  form,
  set,
  label,
  noun,
  account,
  busy,
  allowShared,
  destination,
  repos,
}: {
  form: SourceForm;
  set: SetField;
  label: string;
  /** What the copy calls the place the source is added to. */
  noun: PlaceNoun;
  account: ReturnType<typeof useSourceAccount>;
  busy: boolean;
  allowShared: boolean;
  /** The person picks the place: its field stands where the fixed lines do. */
  destination?: SourceDestination;
  /** The repositories the person reads, which a shared source's documents may describe. */
  repos: readonly CodeRepoSummary[];
}) {
  const connected = form.credentialMode === "connected";
  const worker = form.credentialMode === "worker";
  // Where the place is picked, a shared credential and a recording, which its admins alone
  // add, stay listed, unavailable, with the role they need on the pick. With no pick there
  // is no place to name, so no reason is given.
  const unavailable = !!destination && !allowShared;
  const adminOnly = unavailable && destination.namespace !== null ? needsRole("admin", destination.title) : undefined;
  // A worker subject's connection is listed wherever an account is chosen. A caller who
  // does not administer the place sees it unavailable, with the role its two calls need
  // there; with no pick yet there is no place to name, and it says what the choice is.
  const assignRole = PAGE_OP_MIN_ROLE["knowledge.source.worker_assign"];
  const workerHint =
    allowShared || (destination && destination.namespace === null)
      ? ASSIGN_WORDS.hint
      : destination
        ? needsRole(assignRole, destination.title)
        : noun === "repository"
          ? needsMaintainer(label)
          : needsRole(assignRole, label);
  return (
    <>
      {!destination && (
        <>
          <p className="text-sm">
            Destination: <strong>{label}</strong>
          </p>
          <p className="text-xs text-text-muted">
            The source is added here. To add it somewhere else, close this dialog and open Add a source from that place.
          </p>
        </>
      )}
      {/* Locked while a call runs, so its answer lands on the form it was sent for. */}
      <fieldset disabled={busy} aria-label="Source details" className="space-y-4">
        {destination?.field}
        <TextField
          label="Name (2-32 lower-case letters, digits, - or _, starting with a letter)"
          value={form.name}
          autoComplete="off"
          placeholder="design-docs"
          onChange={(v) => set("name", v)}
          autoFocus
        />
        {/* A worker subject's connection takes the assignment's form in place of a kind,
            an account field, the rule sentence, content and the mining switch. The Kind
            group leaves in place, so the Account group below keeps its focus. */}
        {!worker && (
          <ChoiceGroup
            label="Kind"
            inline
            value={form.kind}
            onChange={(v) => set("kind", v)}
            options={
              destination
                ? KIND_OPTIONS.map((option) =>
                    option.value === "recording" && unavailable
                      ? { ...option, disabled: true, hint: adminOnly }
                      : option,
                  )
                : KIND_OPTIONS.filter((option) => allowShared || option.value !== "recording")
            }
          />
        )}
        {form.kind !== "recording" && (
          <ChoiceGroup
            label="Account"
            value={form.credentialMode}
            onChange={(value) => set("credentialMode", value)}
            options={[
              { value: "connected", label: "My connected account" },
              ...(allowShared || destination
                ? [{ value: "shared" as const, label: "Shared credential", disabled: !allowShared, hint: adminOnly }]
                : []),
              { value: "worker" as const, label: ASSIGN_WORDS.choice, disabled: !allowShared, hint: workerHint },
            ]}
          />
        )}
        {!worker && (
          <>
            {connected && form.kind !== "recording" ? (
              <>
                <SourceAccountField kind={form.kind} account={account} />
                {destination?.hint && <p className="text-xs text-text-muted">{destination.hint}</p>}
              </>
            ) : (
              <PasswordField
                label={credentialLabel(form.kind)}
                value={form.credential}
                autoComplete="new-password"
                onChange={(v) => set("credential", v)}
              />
            )}
            {/* A shared credential has one rule, whatever is added; a connected account's rule
                follows the provider and the account, so only Check's answer states it. A worker
                subject's connection states its rule in its review. */}
            <p className="text-xs text-text-muted">
              {connected
                ? "Who can read the copies depends on the provider and on this account. Check states it."
                : accessRuleWords({ reader_policy: "collection_wide" }, noun).policy}
            </p>
            {form.kind !== "recording" && (
              <ChoiceGroup
                label="Select content"
                value={form.inputMode}
                onChange={(value) => set("inputMode", value)}
                options={[
                  { value: "links", label: "Paste links" },
                  { value: "ids", label: "Enter IDs" },
                ]}
              />
            )}
            {form.inputMode === "links" && form.kind !== "recording" ? (
              <>
                <TextAreaField
                  id="ksrc-links"
                  label="Content links (one per line)"
                  rows={4}
                  value={form.links}
                  onChange={(value) => set("links", value)}
                  aria-describedby="ksrc-link-help"
                />
                <p id="ksrc-link-help" className="text-xs text-text-muted">
                  {form.kind === "gdrive"
                    ? `Paste Drive folders, files, Docs or Slides links. Up to ${MAX_GDRIVE_ITEMS} links.`
                    : form.kind === "notion"
                      ? "Paste up to 20 Notion page or database links."
                      : "Paste up to 20 Linear project links. This imports project documents; issues and comments are not imported."}
                </p>
                {form.kind === "gdrive" && <SourceIncludes form={form} set={set} />}
              </>
            ) : (
              <SourceFields form={form} set={set} />
            )}
            {/* A connected account's copies are mirrored, which are never mined: no switch. */}
            {form.credentialMode === "shared" && (
              <div>
                <Switch
                  label={MINE_DECISIONS_LABEL}
                  checked={form.mineDecisions}
                  onCheckedChange={(on) => set("mineDecisions", on === true)}
                  aria-describedby="ksrc-mining-help"
                />
                <p id="ksrc-mining-help" className="mt-1 text-xs text-text-muted">
                  {MINE_DECISIONS_HELP}
                </p>
              </div>
            )}
          </>
        )}
        {form.credentialMode === "shared" && repos.length > 0 && (
          <SourceRepository form={form} set={set} repos={repos} />
        )}
      </fieldset>
    </>
  );
}
