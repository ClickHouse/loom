import { useRef, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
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
import { Summary } from "../components/ui/Summary";
import { needsMaintainer, PAGE_OP_MIN_ROLE } from "../lib/callReason";
import { docsText } from "../lib/docsText";
import { DEFAULT_EVENT_FIELDS } from "../lib/discussion";
import {
  accessRuleWords,
  addedNotMined,
  addFileType,
  ATTENDEES_NO_RETENTION,
  ATTENDEES_ONLY_TEXT,
  ATTENDEES_READ,
  attendeesOnly,
  AUDIENCE_FIXED_TEXT,
  AUDIENCE_GROUPS_HELP,
  AUDIENCE_OPTIONS,
  AUDIENCE_PLACEHOLDER,
  allDocumentsOnly,
  ASSIGN_WORDS,
  credentialLabel,
  DEFAULT_FILE_TYPES,
  FILE_TYPES,
  FILE_TYPES_SUPPORTED,
  fileTypesProblem,
  GITHUB_INSTALLATION_HELP,
  historyKind,
  keptWithoutRetention,
  KIND_OPTIONS,
  LINEAR_CREDENTIAL_OPTIONS,
  LINEAR_DATA_SETS,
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
  notionExclusions,
  notionWorkspace,
  parseFileTypes,
  PRIVACY_WORDS,
  RECORDING_LINKS_HELP,
  RECORDING_LINKS_LABEL,
  RECORDING_SCOPE_OPTIONS,
  retentionNotReady,
  sharedOnlyKind,
  slackChannelCap,
  STORE_WORDS,
  SUMMARIES_LABEL,
  TRANSCRIBE_LABEL,
  TRANSCRIBE_NOTICE,
  TRANSCRIPT_OPTIONS,
  toggleLinearInclude,
  WAITING_HEADING,
  type PlaceNoun,
  type RecordingAudience,
  type RecordingScope,
  type RecordingTranscripts,
  type SourceForm,
} from "../lib/knowledgeSources";
import { MINING_CHOICE_HELP, MINING_CHOICES, type MiningChoice } from "../lib/decisionMining";
import { needsRole } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { NO_REPO, repoValue } from "../lib/readableRepos";
import type { SourceDestination } from "./KnowledgeSourceDialog";
import { FollowPatterns, PROPOSE_LABELS, PROPOSE_PATTERNS_HELP } from "./FollowPatterns";
import { IssueHistoryFields } from "./IssueHistoryFields";
import { LinearArchived, LinearPrivateTeams } from "./LinearTeamOptions";
import { RetentionFields } from "./RetentionFields";
import { SourceAuthorTags } from "./SourceAuthorTags";
import { SourceComments } from "./SourceComments";
import { ErrorNote } from "./TaskDialogFrame";
import { SourceAccountField, type useSourceAccount } from "./SourceAccountField";
import { TierField } from "./TierField";

export type SetField = <K extends keyof SourceForm>(key: K, value: SourceForm[K]) => void;

/** The File types field's label, what it says under the field, an example for an empty
 *  field, and the action that puts the defaults back. */
const FILE_TYPES_LABEL = "File types to pull";
const FILE_TYPES_HELP =
  "Separate them with commas, semicolons or spaces. Each names a type as Drive lists it: Google Docs, Slides and Sheets files are *.gdoc, *.gslides and *.gsheet.";
const FILE_TYPES_EXAMPLE = "*.pdf, *.gdoc";
const USE_DEFAULT_FILE_TYPES = "Use the default file types";

/** A Drive source's file types: patterns typed in one field, each type Loom reads as a chip
 *  that adds its pattern, and the action that puts the default types back. */
function SourceFileTypes({ form, set }: { form: SourceForm; set: SetField }) {
  const field = useRef<HTMLInputElement>(null);
  const problem = fileTypesProblem(form.fileTypes);
  const named = parseFileTypes(form.fileTypes).include;
  const media = mediaKindsNotice(named);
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

/** A tracker source's teams (unless it reads the whole workspace) and the data sets each
 *  reads, customer requests only on a restricted namespace (`restricted`); who reads its
 *  private teams, members of each one where the deployment offers it (`teamMembers`); and
 *  whether an archived issue is kept. */
function LinearTeamFields({
  form,
  set,
  restricted,
  teamMembers,
}: {
  form: SourceForm;
  set: SetField;
  restricted: boolean;
  teamMembers: boolean;
}) {
  return (
    <>
      {form.linearScope === "teams" && (
        <TextAreaField
          id="ksrc-teams"
          label="Teams (keys such as ENG, or team ids, one per line)"
          rows={3}
          className="font-mono"
          value={form.teams}
          onChange={(v) => set("teams", v)}
        />
      )}
      <fieldset>
        <legend className="mb-1.5 block text-xs font-medium text-text-muted">Data sets to read</legend>
        <div className="flex flex-wrap gap-4">
          {LINEAR_DATA_SETS.filter((o) => restricted || o.value !== "customer_requests").map((o) => (
            <Checkbox
              key={o.value}
              label={o.label}
              checked={form.linearInclude.includes(o.value)}
              onCheckedChange={() => set("linearInclude", toggleLinearInclude(form.linearInclude, o.value))}
            />
          ))}
        </div>
        {!restricted && (
          <p className="mt-1 text-xs text-text-muted">Customer requests are offered on a restricted namespace only.</p>
        )}
      </fieldset>
      <LinearPrivateTeams form={form} set={set} members={teamMembers} />
      <LinearArchived value={form.archived} onChange={(v) => set("archived", v)} />
    </>
  );
}

/** A page store workspace source's exclusion lists, with the count of exclusions it would
 *  hold (`held`: those it holds already and keeps), on the add form and in Edit items. */
export function NotionExclusionFields({
  idPrefix,
  dataSources,
  creators,
  onDataSources,
  onCreators,
  held = 0,
}: {
  idPrefix: string;
  dataSources: string;
  creators: string;
  onDataSources: (value: string) => void;
  onCreators: (value: string) => void;
  held?: number;
}) {
  const count = held + notionExclusions(dataSources, creators).length;
  return (
    <>
      <TextAreaField
        id={`${idPrefix}-excluded-data-sources`}
        label={NOTION_WORKSPACE_WORDS.dataSources}
        rows={2}
        className="font-mono"
        value={dataSources}
        onChange={onDataSources}
        aria-describedby={`${idPrefix}-excluded-data-sources-note`}
      />
      <p id={`${idPrefix}-excluded-data-sources-note`} className="text-xs text-text-muted">
        {NOTION_WORKSPACE_WORDS.dataSourcesNote}
      </p>
      <TextAreaField
        id={`${idPrefix}-excluded-creators`}
        label={NOTION_WORKSPACE_WORDS.creators}
        rows={2}
        className="font-mono"
        value={creators}
        onChange={onCreators}
        aria-describedby={`${idPrefix}-excluded-creators-note`}
      />
      <p id={`${idPrefix}-excluded-creators-note`} className="text-xs text-text-muted">
        {NOTION_WORKSPACE_WORDS.creatorsNote}
      </p>
      <p className="text-xs text-text-muted" aria-live="polite">
        {NOTION_WORKSPACE_WORDS.count(count)}
      </p>
    </>
  );
}

/** A database's id given as an excluded data source: what to do instead, and a button that
 *  puts its data sources in its place. */
export function DatabaseRefusal({
  refusal,
  onReplace,
}: {
  refusal: { database: string; dataSources: string[] };
  onReplace: () => void;
}) {
  return (
    <div className="space-y-2">
      <ErrorNote>{NOTION_WORKSPACE_WORDS.database}</ErrorNote>
      {refusal.dataSources.length > 0 && (
        <Button type="secondary" htmlType="button" onClick={onReplace}>
          {NOTION_WORKSPACE_WORDS.replace(refusal.dataSources.length)}
        </Button>
      )}
    </div>
  );
}

const READ_KEY_FILE = "Read the key from a file";

/** A github source's App: its id, the installation's id and its private key, pasted into
 *  a password field or read from a file, which the add sends as one JSON credential. */
function GithubCredentialFields({ form, set }: { form: SourceForm; set: SetField }) {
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

/** A github repository's switch for its pull requests, in the add and edit forms. */
export const PULLS_LABEL = "Pull requests";
export const PULLS_HELP =
  "Also read each repository's pull requests, with their reviews and comments. The GitHub App installation needs the Pull requests: read permission.";

/** A github source's repositories, and the ignore lists each of them takes in a collapsed
 *  Filters part. */
function GithubFields({ form, set }: { form: SourceForm; set: SetField }) {
  return (
    <>
      <TextAreaField
        id="ksrc-repositories"
        label="Repositories (owner/name or repository links, one per line)"
        rows={3}
        className="font-mono"
        value={form.repositories}
        onChange={(v) => set("repositories", v)}
      />
      <div>
        <Switch
          label={PULLS_LABEL}
          checked={form.pulls}
          onCheckedChange={(on) => set("pulls", on === true)}
          aria-describedby="ksrc-pulls-help"
        />
        <p id="ksrc-pulls-help" className="mt-1 text-xs text-text-muted">
          {PULLS_HELP}
        </p>
      </div>
      <details className="rounded-lg border border-border">
        <Summary className="px-3 py-2.5 text-sm">Filters</Summary>
        <fieldset className="space-y-3 px-3 pb-3">
          <legend className="text-sm">Leave out, in every repository (comma-separated)</legend>
          <TextField
            label="Issues with these labels"
            autoComplete="off"
            value={form.ignoreLabels}
            onChange={(v) => set("ignoreLabels", v)}
          />
          <TextField
            label="Issues opened by these logins"
            autoComplete="off"
            value={form.ignoreIssueAuthors}
            onChange={(v) => set("ignoreIssueAuthors", v)}
          />
          <TextField
            label="Comments by these logins"
            autoComplete="off"
            value={form.ignoreCommentAuthors}
            onChange={(v) => set("ignoreCommentAuthors", v)}
          />
        </fieldset>
      </details>
    </>
  );
}

/** The chosen kind's ids and filters, as the server's config for that kind takes them. */
function SourceFields({
  form,
  set,
  restricted,
  teamMembers,
}: {
  form: SourceForm;
  set: SetField;
  restricted: boolean;
  teamMembers: boolean;
}) {
  if (linearTeams(form))
    return <LinearTeamFields form={form} set={set} restricted={restricted} teamMembers={teamMembers} />;
  if (notionWorkspace(form))
    return (
      <NotionExclusionFields
        idPrefix="ksrc"
        dataSources={form.excludedDataSources}
        creators={form.excludedCreators}
        onDataSources={(v) => set("excludedDataSources", v)}
        onCreators={(v) => set("excludedCreators", v)}
      />
    );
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
          <SourceFileTypes form={form} set={set} />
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
      return <RecordingFields form={form} set={set} />;
    case "slack":
      return <SlackFields form={form} set={set} />;
    case "github":
      return <GithubFields form={form} set={set} />;
  }
}

/** A recording source's fields: whose meetings it reads, who reads the copies, and its
 *  recording links, which only attendees turns off with the sentence the server answers.
 *  `edit`: a stored source's, whose audience is shown and never changed, and whose links
 *  Privacy and retention sets. */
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
          <p>Who reads the copies: {AUDIENCE_OPTIONS.find((o) => o.value === form.audience)?.label}</p>
          <p className="mt-1 text-xs text-text-muted">{AUDIENCE_FIXED_TEXT}</p>
        </div>
      ) : (
        <div>
          <Select
            id="ksrc-audience"
            label="Who reads the copies"
            value={form.audience || (scoped ? undefined : "namespace")}
            placeholder={AUDIENCE_PLACEHOLDER}
            onSelect={chooseAudience}
            options={AUDIENCE_OPTIONS.map((o) => ({ value: o.value, label: o.label }))}
            aria-describedby={attendees ? "ksrc-attendees-only" : undefined}
          />
          {attendees && (
            <p id="ksrc-attendees-only" className="mt-1 text-xs text-text-muted">
              {ATTENDEES_ONLY_TEXT}
            </p>
          )}
        </div>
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

/** The Follow channels switch's label and what the form says under it. */
export const FOLLOW_CHANNELS_LABEL =
  "Follow channels: read every public channel the app is in, each after its notice is confirmed";
export const FOLLOW_NOTHING_READ = `Nothing is read until you confirm each channel's notice under ${WAITING_HEADING}.`;
/** The Propose channels by name switch's label and what the form says under it. */
export const PROPOSE_CHANNELS_LABEL = "Propose channels by name";
export const PROPOSE_NOTHING_READ =
  "Propose public channels whose names match; nothing is joined or read until you confirm each one and add the app.";

/** A slack form's Propose channels by name switch and its patterns, on the add form and
 *  in Edit items. */
export function ProposeSwitch({
  idPrefix,
  on,
  include,
  exclude,
  onSwitch,
  onInclude,
  onExclude,
}: {
  idPrefix: string;
  on: boolean;
  include: string;
  exclude: string;
  onSwitch: (on: boolean) => void;
  onInclude: (text: string) => void;
  onExclude: (text: string) => void;
}) {
  return (
    <>
      <div>
        <Switch
          label={PROPOSE_CHANNELS_LABEL}
          checked={on}
          onCheckedChange={(v) => onSwitch(v === true)}
          aria-describedby={`${idPrefix}-propose-note`}
        />
        <p id={`${idPrefix}-propose-note`} className="mt-1 text-xs text-text-muted">
          {PROPOSE_NOTHING_READ}
        </p>
      </div>
      {on && (
        <FollowPatterns
          idPrefix={`${idPrefix}-propose`}
          include={include}
          exclude={exclude}
          onInclude={onInclude}
          onExclude={onExclude}
          labels={PROPOSE_LABELS}
          help={PROPOSE_PATTERNS_HELP}
        />
      )}
    </>
  );
}

/** What the channel cap is counted beside: the follow item, the propose item, or both. */
function besideItems(form: SourceForm): string {
  if (form.follow && form.propose) return " beside the follow and propose items";
  if (form.follow) return " beside the follow item";
  return form.propose ? " beside the propose item" : "";
}

/** A slack source's channels, its follow patterns, its window of earlier threads, and a
 *  contact the notice carries, which stays in the form. */
function SlackFields({ form, set }: { form: SourceForm; set: SetField }) {
  return (
    <>
      <div>
        <Switch
          label={FOLLOW_CHANNELS_LABEL}
          checked={form.follow}
          onCheckedChange={(on) => set("follow", on === true)}
          aria-describedby="ksrc-follow-note"
        />
        <p id="ksrc-follow-note" className="mt-1 text-xs text-text-muted">
          {FOLLOW_NOTHING_READ}
        </p>
      </div>
      {form.follow && (
        <FollowPatterns
          idPrefix="ksrc"
          include={form.followInclude}
          exclude={form.followExclude}
          onInclude={(v) => set("followInclude", v)}
          onExclude={(v) => set("followExclude", v)}
        />
      )}
      <ProposeSwitch
        idPrefix="ksrc"
        on={form.propose}
        include={form.proposeInclude}
        exclude={form.proposeExclude}
        onSwitch={(on) => set("propose", on)}
        onInclude={(v) => set("proposeInclude", v)}
        onExclude={(v) => set("proposeExclude", v)}
      />
      <div>
        <TextAreaField
          id="ksrc-channels"
          label={form.follow || form.propose ? "Channels (optional)" : "Channels"}
          rows={3}
          className="font-mono"
          value={form.channels}
          onChange={(v) => set("channels", v)}
          aria-describedby="ksrc-channels-help"
        />
        <p id="ksrc-channels-help" className="mt-1 text-xs text-text-muted">
          Links or ids, one per line; up to {slackChannelCap(form.follow, form.propose)}
          {besideItems(form)}. Link a channel, not a message.
        </p>
      </div>
      <div>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span>Also read threads started in the last</span>
          <div className="w-24">
            <NumberField
              value={form.backfillDays}
              onChange={(v: string) => set("backfillDays", v)}
              min={0}
              max={MAX_BACKFILL_DAYS}
              aria-label="Days of earlier threads to read, 0 to 3,650"
              aria-describedby="ksrc-backfill-help"
            />
          </div>
          <span>days</span>
        </div>
        <p id="ksrc-backfill-help" className="mt-1 text-xs text-text-muted">
          Also used for channels added later and for Read again; you can change it. A thread started earlier is never
          read, even if people reply to it later.
        </p>
      </div>
      <div>
        <TextField
          label="Contact for removal requests (optional)"
          placeholder="privacy@example.com"
          autoComplete="off"
          value={form.contact}
          onChange={(v) => set("contact", v)}
          aria-describedby="ksrc-contact-help"
        />
        <p id="ksrc-contact-help" className="mt-1 text-xs text-text-muted">
          An email address or a channel. It is added to the notice; Loom does not store it.
        </p>
      </div>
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
  /** The deployment's tier as the last check or a refusal named it; "" before either, or
   *  when it sets none. A tier that differs from it shows the override reason field. */
  deploymentTier?: string;
}) {
  const whoami = useStore((s) => s.whoami);
  const connected = form.credentialMode === "connected";
  const worker = form.credentialMode === "worker";
  // Why the new shared source is never mined: rolling, or kept in the namespace's mirror.
  const notMined = addedNotMined(form);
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
            {/* A shared credential has one rule, whatever is added; a connected account's rule
                follows the provider and the account, so only Check's answer states it. A worker
                subject's connection states its rule in its review. */}
            <p className="text-xs text-text-muted">
              {connected
                ? "Who can read the copies depends on the provider and on this account. Check states it."
                : accessRuleWords({ reader_policy: "collection_wide" }, noun).policy}
            </p>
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
                {form.kind === "gdrive" && <SourceFileTypes form={form} set={set} />}
              </>
            ) : (
              <SourceFields form={form} set={set} restricted={restricted} teamMembers={teamMembers} />
            )}
            {form.kind === "slack" && form.credentialMode === "shared" && slackPrivate}
            {/* A connected account's copies are mirrored, which are never mined: no control.
                A shared source never mined, rolling or mirrored by its audience, shows the
                reason alone. The default sends nothing, as the form cannot know the origin's
                default before the answer. */}
            {form.credentialMode === "shared" && (
              <div>
                {notMined ? (
                  <p className="text-sm">
                    {MINE_DECISIONS_LABEL}: {notMined}
                  </p>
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
