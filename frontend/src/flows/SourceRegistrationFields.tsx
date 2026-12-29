import { useEffect, useRef, type MutableRefObject, type ReactNode } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { CodeRepoSummary } from "../api/code";
import { Chip } from "../components/ui/Chip";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { described, fieldError } from "../components/ui/fieldError";
import { needsMaintainer, PAGE_OP_MIN_ROLE } from "../lib/callReason";
import { docsText } from "../lib/docsText";
import { DEFAULT_EVENT_FIELDS } from "../lib/discussion";
import {
  addedNotMined,
  addedPerItem,
  addFileType,
  ATTENDEES_NO_RETENTION,
  ATTENDEES_ONLY_TEXT,
  ATTENDEES_READ,
  attendeesOnly,
  AUDIENCE_FIXED_TEXT,
  AUDIENCE_GROUPS_HELP,
  allDocumentsOnly,
  allFileTypesChecked,
  ASSIGN_WORDS,
  credentialLabel,
  DEFAULT_FILE_TYPES,
  FILE_TYPES,
  FILE_TYPES_SUPPORTED,
  fileTypesProblem,
  historyKind,
  isRolling,
  keptWithoutRetention,
  KIND_OPTIONS,
  LINEAR_CREDENTIAL_OPTIONS,
  LINEAR_SCOPE_OPTIONS,
  linearApp,
  linearTeams,
  MAX_AUDIENCE_GROUPS,
  MAX_BACKFILL_DAYS,
  MAX_GDRIVE_ITEMS,
  MAX_RECORDING_PEOPLE,
  mediaKindsNotice,
  MINE_DECISIONS_LABEL,
  NO_FILE_TYPE,
  NOTION_WORKSPACE_WORDS,
  notionWorkspace,
  parseFileTypes,
  PER_ITEM_MINING_LINE,
  pressAllFileTypes,
  PRIVACY_WORDS,
  RECORDING_LINKS_HELP,
  RECORDING_LINKS_LABEL,
  RECORDING_SCOPE_OPTIONS,
  RECORDING_WHO_READS,
  recordingPathWord,
  retentionNotReady,
  ROLLING_MINING_HELP,
  sharedOnlyKind,
  STORE_WORDS,
  SUMMARIES_LABEL,
  TRANSCRIBE_LABEL,
  TRANSCRIBE_NOTICE,
  TRANSCRIPT_OPTIONS,
  type PlaceNoun,
  type RecordingAudience,
  type RecordingScope,
  type RecordingTranscripts,
  type SetField,
  type SourceForm,
} from "../lib/knowledgeSources";
import { MINING_CHOICE_HELP, MINING_CHOICES, type MiningChoice } from "../lib/decisionMining";
import { needsRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { NO_REPO, repoValue } from "../lib/readableRepos";
import type { SourceDestination } from "./KnowledgeSourceDialog";
import { IssueHistoryFields } from "./IssueHistoryFields";
import { RetentionFields } from "./RetentionFields";
import { SourceAuthorTags } from "./SourceAuthorTags";
import { SourceComments } from "./SourceComments";
import { SourceAccountField, type useSourceAccount } from "./SourceAccountField";
import { TierField } from "./TierField";
import { GithubCredentialFields } from "./sourceKinds/github";
import { kindFieldsFor } from "./sourceKinds";

/** The File types field's label, what it says under the field, an example for an empty
 *  field, and the action that puts the defaults back. */
const FILE_TYPES_LABEL = "File types to pull";
const FILE_TYPES_HELP =
  "Separate them with commas, semicolons or spaces. Each names a type as Drive lists it: Google Docs, Slides and Sheets files are *.gdoc, *.gslides and *.gsheet.";
const FILE_TYPES_EXAMPLE = "*.pdf, *.gdoc";
const USE_DEFAULT_FILE_TYPES = "Use the default file types";
/** The checkbox that names every type Loom reads from Drive, and what it says under it.
 *  What transcribing the audio and video takes is the field's own line, shown once it
 *  names them: a deployment without a transcriber is flagged by Check, not refused here. */
const ALL_FILE_TYPES_LABEL = "All file types";
const ALL_FILE_TYPES_HELP =
  "Every type Loom reads from Drive, audio and video included. Any other file, such as an image or an archive, is skipped.";

/** A Drive source's file types: patterns typed in one field, a checkbox that names every
 *  type or puts back what the field held, each type Loom reads as a chip that adds its
 *  pattern, and the action that puts the default types back. */
function SourceFileTypes({
  form,
  set,
  fileTypesAtTick,
}: {
  form: SourceForm;
  set: SetField;
  fileTypesAtTick: MutableRefObject<string>;
}) {
  const field = useRef<HTMLInputElement>(null);
  const problem = fileTypesProblem(form.fileTypes);
  const named = parseFileTypes(form.fileTypes).include;
  const media = mediaKindsNotice(named);
  const all = allFileTypesChecked(form.fileTypes);
  return (
    <div>
      <TextField
        ref={field}
        id="ksrc-file-types"
        label={FILE_TYPES_LABEL}
        className="font-mono"
        autoComplete="off"
        spellCheck={false}
        placeholder={FILE_TYPES_EXAMPLE}
        value={form.fileTypes}
        onChange={(v) => set("fileTypes", v)}
        {...described(
          media ? "ksrc-file-types-help ksrc-file-types-media" : "ksrc-file-types-help",
          fieldError(
            "ksrc-file-types-error",
            problem && problem !== NO_FILE_TYPE ? `${problem} ${FILE_TYPES_SUPPORTED}` : problem,
          ),
        )}
      />
      <p id="ksrc-file-types-help" className="mt-1 text-xs text-text-muted">
        {FILE_TYPES_HELP}
      </p>
      {media && (
        <p id="ksrc-file-types-media" className="mt-1 text-xs text-text-muted">
          {media}
        </p>
      )}
      <div className="mt-1.5">
        <Checkbox
          id="ksrc-file-types-all"
          label={ALL_FILE_TYPES_LABEL}
          checked={all}
          onCheckedChange={() => {
            if (all !== true) fileTypesAtTick.current = form.fileTypes;
            set("fileTypes", pressAllFileTypes(form.fileTypes, fileTypesAtTick.current));
          }}
          aria-describedby="ksrc-file-types-all-help"
        />
        <p id="ksrc-file-types-all-help" className="mt-1 text-xs text-text-muted">
          {ALL_FILE_TYPES_HELP}
        </p>
      </div>
      {/* A type the field names already is off: adding it again would change nothing. A chip
          pressed turns off with its pattern added, so the focus goes to the field it added to. */}
      <fieldset className="mt-1.5">
        <legend className="sr-only">Add a file type</legend>
        <div className="flex flex-wrap items-center gap-1.5">
          {FILE_TYPES.map((t) => (
            <Chip
              key={t.value}
              label={t.pattern}
              ariaLabel={`Add ${t.pattern}`}
              mono
              outline
              disabled={named.includes(t.value)}
              onClick={() => {
                set("fileTypes", addFileType(form.fileTypes, t.value));
                field.current?.focus();
              }}
            />
          ))}
        </div>
      </fieldset>
      <div className="mt-1.5">
        <Link component="button" type="button" size="sm" onClick={() => set("fileTypes", DEFAULT_FILE_TYPES)}>
          {USE_DEFAULT_FILE_TYPES}
        </Link>
      </div>
    </div>
  );
}

/** The chosen kind's ids and filters, as the server's config for that kind takes them: a native
 *  kind's from its own module under `sourceKinds/`. */
function SourceFields({
  form,
  set,
  noun,
  restricted,
  teamMembers,
  onRouteCustomerRequests,
  fileTypesAtTick,
}: {
  form: SourceForm;
  set: SetField;
  noun: PlaceNoun;
  restricted: boolean;
  teamMembers: boolean;
  onRouteCustomerRequests?: () => void;
  fileTypesAtTick: MutableRefObject<string>;
}) {
  const fields = kindFieldsFor(form.kind);
  if (fields) {
    const { ItemsFields, OptionsFields } = fields;
    const props = { form, set, noun, restricted, teamMembers, onRouteCustomerRequests };
    return (
      <>
        <ItemsFields {...props} />
        {OptionsFields && <OptionsFields {...props} />}
      </>
    );
  }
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
          <SourceFileTypes form={form} set={set} fileTypesAtTick={fileTypesAtTick} />
        </>
      );
    case "recording":
      return <RecordingFields form={form} set={set} />;
  }
}

/** A recording source's fields: whose meetings it reads, who reads the copies (its Who
 *  reads choice, which is its audience), and its recording links, which Per item turns off
 *  with the sentence the server answers. `edit`: a stored source's, whose audience is shown
 *  and never changed, and whose links Privacy and retention sets. */
export function RecordingFields({ form, set, edit = false }: { form: SourceForm; set: SetField; edit?: boolean }) {
  const scoped = form.recordingScope !== "ids";
  const attendees = attendeesOnly(form);
  const chooseAudience = (v: string) => {
    set("audience", v as RecordingAudience);
    if (v !== "participants") return;
    // The controls that need the copies in the namespace go, and come back empty when
    // everyone in the namespace is chosen again.
    set("retentionOn", false);
    set("followStore", false);
    set("recordingLinks", false);
  };
  return (
    <>
      <Select
        id="ksrc-recording-scope"
        label="Reads"
        value={form.recordingScope}
        onSelect={(v) => set("recordingScope", v as RecordingScope)}
        options={RECORDING_SCOPE_OPTIONS.map((o) => ({ value: o.value, label: o.label }))}
      />
      {!scoped && (
        <TextAreaField
          id="ksrc-meetings"
          label="Meetings (meeting ids, one per line)"
          rows={3}
          className="font-mono"
          value={form.meetings}
          onChange={(v) => set("meetings", v)}
        />
      )}
      {form.recordingScope === "users" && (
        <TextAreaField
          id="ksrc-people"
          label={`People (store user ids or emails, one per line; up to ${MAX_RECORDING_PEOPLE})`}
          rows={3}
          className="font-mono"
          value={form.people}
          onChange={(v) => set("people", v)}
        />
      )}
      {scoped && (
        <>
          <TextAreaField
            id="ksrc-excluded"
            label="Excluded people (store user ids or emails, one per line)"
            rows={2}
            className="font-mono"
            value={form.excludedPeople}
            onChange={(v) => set("excludedPeople", v)}
          />
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span>Read meetings of the last</span>
            <div className="w-24">
              <NumberField
                value={form.recordingBackfillDays}
                onChange={(v: string) => set("recordingBackfillDays", v)}
                min={1}
                max={MAX_BACKFILL_DAYS}
                aria-label="Days of meetings to read, 1 to 3,650"
              />
            </div>
            <span>days</span>
          </div>
        </>
      )}
      <Select
        id="ksrc-transcripts"
        label="Transcripts"
        value={form.recordingTranscripts}
        onSelect={(v) => set("recordingTranscripts", v as RecordingTranscripts)}
        options={TRANSCRIPT_OPTIONS.map((o) => ({ value: o.value, label: o.label }))}
      />
      <Switch
        label={SUMMARIES_LABEL}
        checked={form.recordingSummaries}
        onCheckedChange={(on) => set("recordingSummaries", on === true)}
      />
      <div>
        <Switch
          label={TRANSCRIBE_LABEL}
          checked={form.recordingTranscribe}
          onCheckedChange={(on) => set("recordingTranscribe", on === true)}
          aria-describedby={form.recordingTranscribe ? "ksrc-transcribe-notice" : undefined}
        />
        {form.recordingTranscribe && (
          <p id="ksrc-transcribe-notice" className="mt-1 text-xs text-text-muted">
            {TRANSCRIBE_NOTICE}
          </p>
        )}
      </div>
      {edit ? (
        <div className="text-sm">
          <p>Who reads: {recordingPathWord(attendees ? "participants" : "namespace")}</p>
          <p className="mt-1 text-xs text-text-muted">{AUDIENCE_FIXED_TEXT}</p>
        </div>
      ) : (
        // Listed meetings start read by the namespace; a scope that reads people starts
        // with no choice, which keeps Check off until one is made.
        <ChoiceGroup
          label="Who reads"
          value={form.audience || (scoped ? "" : "namespace")}
          onChange={chooseAudience}
          options={RECORDING_WHO_READS}
          description={attendees ? ATTENDEES_ONLY_TEXT : undefined}
        />
      )}
      {attendees && (
        <div>
          <TextAreaField
            id="ksrc-groups"
            label={`Groups on every copy's list (group emails, one per line; up to ${MAX_AUDIENCE_GROUPS})`}
            rows={2}
            className="font-mono"
            value={form.audienceGroups}
            onChange={(v) => set("audienceGroups", v)}
            aria-describedby="ksrc-groups-help"
          />
          <p id="ksrc-groups-help" className="mt-1 text-xs text-text-muted">
            {AUDIENCE_GROUPS_HELP}
          </p>
        </div>
      )}
      {!edit && (
        <div>
          <Switch
            label={RECORDING_LINKS_LABEL}
            checked={form.recordingLinks && !attendees}
            disabled={attendees}
            onCheckedChange={(on) => set("recordingLinks", on === true)}
            aria-describedby="ksrc-recording-links-help"
          />
          <p id="ksrc-recording-links-help" className="mt-1 text-xs text-text-muted">
            {RECORDING_LINKS_HELP}
          </p>
        </div>
      )}
    </>
  );
}

/** A shared source's retention from its first sync: off unless switched on; a kind this
 *  build applies none to stays off, with why. */
function SourceRetention({ form, set }: { form: SourceForm; set: SetField }) {
  const attendees = attendeesOnly(form);
  const notReady = attendees ? ATTENDEES_NO_RETENTION : retentionNotReady(form.kind);
  const on = form.retentionOn && !notReady;
  return (
    <div className="space-y-3">
      <div>
        <Switch
          label={PRIVACY_WORDS.deleteAutomatically}
          checked={on}
          disabled={!!notReady}
          onCheckedChange={(v) => set("retentionOn", v === true)}
          aria-describedby={on ? undefined : "ksrc-retention-help"}
        />
        {!on && (
          <p id="ksrc-retention-help" className="mt-1 text-xs text-text-muted">
            {notReady || keptWithoutRetention(form.kind, form.followStore)}
          </p>
        )}
      </div>
      {on && (
        <RetentionFields
          kind={form.kind}
          days={form.retentionDays}
          scope={allDocumentsOnly(form.kind) ? "all" : form.retentionScope}
          onDays={(v) => set("retentionDays", v)}
          onScope={(v) => set("retentionScope", v)}
        />
      )}
      {/* A new source holds nothing to check: deleting what Zoom deleted is on from its first sync. */}
      {form.kind === "recording" && (
        <div>
          <Switch
            label={STORE_WORDS.label}
            checked={form.followStore && !attendeesOnly(form)}
            disabled={attendeesOnly(form)}
            onCheckedChange={(v) => set("followStore", v === true)}
            aria-describedby="ksrc-follow-help"
          />
          <p id="ksrc-follow-help" className="mt-1 text-xs text-text-muted">
            {STORE_WORDS.help}
          </p>
        </div>
      )}
    </div>
  );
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
  slackPrivate,
  restricted = false,
  teamMembers = false,
  onRouteCustomerRequests,
  deploymentTier = "",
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
  /** A shared slack source's Private channels section, under its channels. */
  slackPrivate?: ReactNode;
  /** The namespace is restricted: a tracker source may read customer requests. */
  restricted?: boolean;
  /** A tracker source of teams may keep its private teams for each team's members. */
  teamMembers?: boolean;
  /** Opens a second Add a source for a tracker's customer requests, which this place does
   *  not read. */
  onRouteCustomerRequests?: () => void;
  /** The deployment's tier as the last check or a refusal named it; "" before either, or
   *  when it sets none. A tier that differs from it shows the override reason field. */
  deploymentTier?: string;
}) {
  const whoami = useStore((s) => s.whoami);
  // The File types field as it stood when All file types was ticked, which unticking puts
  // back; "" once the field stops naming every type, as the tick no longer holds. Held
  // here, which stays mounted, so a switch between Enter IDs and Paste links keeps it.
  const fileTypesAtTick = useRef("");
  const allFileTypes = allFileTypesChecked(form.fileTypes) === true;
  useEffect(() => {
    if (!allFileTypes) fileTypesAtTick.current = "";
  }, [allFileTypes]);
  const connected = form.credentialMode === "connected";
  const worker = form.credentialMode === "worker";
  // Why the new shared source is never mined: rolling, with copies that each have their own
  // readers. Any other rolling one is mined only once its own switch is on.
  const notMined = addedNotMined(form);
  const rolling = isRolling({ kind: form.kind });
  // The tracker kind whose issue history the source reads; null for any other source.
  const history = historyKind(form);
  // Where the place is picked, a shared credential, a recording and a slack source, which its admins alone
  // add, stay listed, unavailable, with the role they need on the pick. With no pick there
  // is no place to name, so no reason is given.
  const unavailable = !!destination && !allowShared;
  const adminOnly =
    unavailable && destination.namespace !== null ? needsRole("admin", destination.title, whoami) : undefined;
  // A worker subject's connection is listed wherever an account is chosen. A caller who
  // does not administer the place sees it unavailable, with the role its two calls need
  // there; with no pick yet there is no place to name, and it says what the choice is.
  const assignRole = PAGE_OP_MIN_ROLE["knowledge.source.worker_assign"];
  const workerHint =
    allowShared || (destination && destination.namespace === null)
      ? ASSIGN_WORDS.hint
      : destination
        ? needsRole(assignRole, destination.title, whoami)
        : noun === "repository"
          ? needsMaintainer(label, whoami)
          : needsRole(assignRole, label, whoami);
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
        {destination?.field(attendeesOnly(form) ? ATTENDEES_READ : undefined)}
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
                    sharedOnlyKind(option.value) && unavailable
                      ? { ...option, disabled: true, hint: adminOnly }
                      : option,
                  )
                : KIND_OPTIONS.filter((option) => allowShared || !sharedOnlyKind(option.value))
            }
          />
        )}
        {!sharedOnlyKind(form.kind) && (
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
            {connected && form.kind !== "recording" && form.kind !== "slack" && form.kind !== "github" ? (
              <>
                <SourceAccountField kind={form.kind} account={account} />
                {destination?.hint && <p className="text-xs text-text-muted">{destination.hint}</p>}
              </>
            ) : (
              <>
                {form.kind === "linear" && (
                  <ChoiceGroup
                    label="Credential"
                    value={form.linearCredential}
                    onChange={(value) => set("linearCredential", value)}
                    options={LINEAR_CREDENTIAL_OPTIONS}
                  />
                )}
                {form.kind === "github" ? (
                  <GithubCredentialFields form={form} set={set} />
                ) : linearApp(form) ? (
                  <>
                    <TextField
                      label="Client ID"
                      autoComplete="off"
                      value={form.clientId}
                      onChange={(v) => set("clientId", v)}
                    />
                    <PasswordField
                      label="Client secret (stored encrypted, never shown again)"
                      value={form.clientSecret}
                      autoComplete="new-password"
                      onChange={(v) => set("clientSecret", v)}
                    />
                    <p className="text-xs text-text-muted">
                      An app installed with the read scope. Loom mints its token, accepts only a read-only one and never
                      stores it.
                    </p>
                  </>
                ) : (
                  <PasswordField
                    label={credentialLabel(form.kind)}
                    value={form.credential}
                    autoComplete="new-password"
                    onChange={(v) => set("credential", v)}
                  />
                )}
              </>
            )}
            {/* A connected account's rule follows the provider and the account, so only Check's
                answer states it; a shared credential's follows the Who reads path picked among
                Check's offers, which the dialog's Who reads states. A worker subject's
                connection states its rule in its review. */}
            {connected && (
              <p className="text-xs text-text-muted">
                Who can read the copies depends on the provider and on this account. Check states it.
              </p>
            )}
            {form.kind === "linear" && form.credentialMode === "shared" && (
              <ChoiceGroup
                label="Read"
                value={form.linearScope}
                onChange={(value) => set("linearScope", value)}
                options={LINEAR_SCOPE_OPTIONS}
              />
            )}
            {form.kind === "notion" && form.credentialMode === "shared" && (
              <div>
                <Switch
                  label={NOTION_WORKSPACE_WORDS.label}
                  checked={form.notionWorkspace}
                  onCheckedChange={(on) => set("notionWorkspace", on === true)}
                  aria-describedby="ksrc-notion-workspace-help"
                />
                <p id="ksrc-notion-workspace-help" className="mt-1 text-xs text-text-muted">
                  {NOTION_WORKSPACE_WORDS.help}
                  {form.notionWorkspace &&
                    " With collection-wide access, every collection reader can read every imported page. Use a separate integration and collection for restricted pages."}
                </p>
              </div>
            )}
            {!sharedOnlyKind(form.kind) && !linearTeams(form) && !notionWorkspace(form) && (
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
            {form.inputMode === "links" &&
            !sharedOnlyKind(form.kind) &&
            !linearTeams(form) &&
            !notionWorkspace(form) ? (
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
                {form.kind === "gdrive" && <SourceFileTypes form={form} set={set} fileTypesAtTick={fileTypesAtTick} />}
              </>
            ) : (
              <SourceFields
                form={form}
                set={set}
                noun={noun}
                restricted={restricted}
                teamMembers={teamMembers}
                onRouteCustomerRequests={onRouteCustomerRequests}
                fileTypesAtTick={fileTypesAtTick}
              />
            )}
            {form.kind === "slack" && form.credentialMode === "shared" && slackPrivate}
            {/* A connected account is never mined: no control. A rolling shared source whose
                copies each have their own readers shows the reason alone, any other rolling
                one has its own switch, off until turned on, since it takes no default, and
                one whose copies each have their own readers (mirrored, observed, or kept for
                its members or attendees) says who reads its decisions. The default sends
                nothing, as the form cannot know the origin's default before the answer. */}
            {form.credentialMode === "shared" && (
              <div>
                {notMined ? (
                  <p className="text-sm">
                    {MINE_DECISIONS_LABEL}: {notMined}
                  </p>
                ) : rolling ? (
                  <>
                    <Switch
                      label={MINE_DECISIONS_LABEL}
                      checked={form.mineRolling}
                      onCheckedChange={(on) => set("mineRolling", on === true)}
                      aria-describedby="ksrc-mining-help"
                    />
                    <p id="ksrc-mining-help" className="mt-1 text-xs text-text-muted">
                      {ROLLING_MINING_HELP}
                    </p>
                  </>
                ) : (
                  <>
                    <Select
                      label={MINE_DECISIONS_LABEL}
                      value={form.mineDecisions}
                      onSelect={(v) => set("mineDecisions", v as MiningChoice)}
                      options={[...MINING_CHOICES]}
                      aria-describedby="ksrc-mining-help"
                    />
                    <p id="ksrc-mining-help" className="mt-1 text-xs text-text-muted">
                      {MINING_CHOICE_HELP}
                      {addedPerItem(form) && ` ${PER_ITEM_MINING_LINE}`}
                    </p>
                  </>
                )}
              </div>
            )}
            {/* Only a source whose copies live here takes retention. */}
            {form.credentialMode === "shared" && <SourceRetention form={form} set={set} />}
          </>
        )}
        {form.credentialMode === "shared" && repos.length > 0 && (
          <SourceRepository form={form} set={set} repos={repos} />
        )}
        {/* A connected account's source takes no kind options. */}
        {form.credentialMode === "shared" && (
          <SourceAuthorTags
            value={form.authorTags}
            onChange={(v) => set("authorTags", v)}
            id="ksrc-author-tags"
            kind={form.kind}
          />
        )}
        {form.credentialMode === "shared" && form.kind === "gdrive" && (
          <SourceComments checked={form.comments} onChange={(v) => set("comments", v)} id="ksrc-comments" />
        )}
        {history && (
          <IssueHistoryFields
            id="ksrc-history-fields"
            kind={history}
            value={form.historyFields ?? DEFAULT_EVENT_FIELDS[history]}
            onChange={(v) => set("historyFields", v)}
          />
        )}
        {/* An assignment to a worker subject takes no tier: the source's settings set it. */}
        {!worker && (
          <TierField
            id="ksrc-tier"
            value={form.tier}
            onValue={(v) => set("tier", v)}
            reason={form.tierReason}
            onReason={(v) => set("tierReason", v)}
            admin={allowShared}
            namespace={destination?.title ?? label}
            deploymentTier={deploymentTier}
          />
        )}
      </fieldset>
    </>
  );
}
