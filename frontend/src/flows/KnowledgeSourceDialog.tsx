/**
 * Adding, checking, syncing, rotating and retiring a namespace's document source, and
 * accepting the loss of the copies an assigned source's held retirement keeps.
 * Loaded on first use, behind `lazy()`, by the Sources list (a repository card's, or the
 * Library's).
 *
 * Check probes the selected links or IDs before Add stores a source, and its answer
 * states who would read the copies: Add waits for a rule this dashboard words. Where the
 * person picks the destination (the Library), every call goes to the pick, and Add reads
 * who can see it once more and adds only when that is what the check's review said. Own
 * connected accounts use the server's caller binding. Shared credentials remain in dialog
 * memory, clear when their provider or account mode changes, and are never displayed. A
 * worker subject's connection, the third account, takes no kind, content or credential:
 * the same dialog shows the assignment's form in place of them, with Review and Save in
 * place of Check and Add, and nothing of it is sent as an add.
 */
import { lazy, type ReactNode, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  addKnowledgeSource,
  checkKnowledgeSource,
  inspectKnowledgeSource,
  removeKnowledgeSource,
  rotateKnowledgeSource,
  syncKnowledgeSourceNow,
  parseKnowledgeSourceLinks,
  type KnowledgeSourceParsedLink,
} from "../api/knowledgeSources";
import { retireEffects } from "../lib/deletedDocuments";
import { ApiError, writeWarning } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { tierRefusal } from "../lib/environmentTiers";
import { NotAppliedError, notApplied } from "../lib/notApplied";
import { canCallOwnConnections } from "../lib/ownConnections";
import {
  DUPLICATE_REASON_CHARS,
  DUPLICATE_REASON_HINT,
  DUPLICATE_REASON_LABEL,
  type KnowledgeSourceWarning,
  registeredWarnings,
} from "../lib/sourceCovering";
import { useStore } from "../lib/state";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { useReadableRepos } from "../lib/readableRepos";
import { AcknowledgementPanel } from "./AcknowledgementPanel";
import { useSourceAccount } from "./SourceAccountField";
import { SourceRegistrationFields } from "./SourceRegistrationFields";
import { DatabaseRefusal } from "./sourceKinds/notion";
import { SourceLinkPreview, validateSourceLinkPreview } from "./SourceLinkPreview";
import { RecordingAttestation, SlackAttestation, SlackRefusal } from "./SlackNotice";
import { SlackPrivateChannels, useClassification } from "./SlackPrivateChannels";
import { PRIVATE_TEAMS_ATTESTED_ID } from "./sourceKinds/linear";
import { FIRST_ASK, RemovalAskFields } from "./RemovalAskFields";
import { SourceChecklist } from "./SourceChecklist";
import {
  ACCEPT_ABSENT_IGNORED,
  ACCEPT_ABSENT_SUBMIT,
  acceptAbsentDescription,
  acceptAbsentOnly,
  acceptAbsentRequested,
  acceptAbsentTitle,
  accessRuleWords,
  PATH_POLICY,
  pathWord,
  type PathOffer,
  type SourceExposure,
  actorScope,
  ASSIGN_WORDS,
  CHANNEL_SHORT,
  channelLabel,
  channelName,
  checkLines,
  CLEARED_CREDENTIAL,
  copiesWords,
  databaseNotDataSource,
  emptyAssignmentDraft,
  customerRequestsForm,
  emptySourceForm,
  formFollowStore,
  githubFormChange,
  isRequesterInvalid,
  KIND_FORM,
  KIND_OPTIONS,
  linearTeams,
  missingScopeLine,
  missingScopesLines,
  normalisedName,
  NOTHING_CHANGED,
  notionWorkspace,
  notRemovedForGoodMessage,
  privateRepositories,
  privateRepositoriesLabel,
  probeReach,
  REMOVAL_WORDS,
  removedForGoodMessage,
  replaceDatabaseRow,
  retiredMessage,
  retireRetentionLines,
  rotateCredentialLabel,
  sharedOnlyKind,
  slackFollowOnly,
  ATTENDEES_READ,
  attendeesOnly,
  needsParticipantsNotice,
  noticeFormChange,
  recordingAbout,
  recordingRefusal,
  SOURCE_FIELD_LABELS,
  SOURCE_FIELD_THEN,
  STORE_WORDS,
  slackRefusalLines,
  SLACK_PRIVATE_ABOUT,
  sourceAddSent,
  sourceFormFingerprint,
  sourceFormProblems,
  sourceFormTouched,
  sourceLinks,
  sourceNameProblem,
  syncRequestWords,
  transcriptionLines,
  WORKER_CONTROL_UNSERVED,
  type AccessRule,
  type AssignmentDraft,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
  type KnowledgeSourceCheckLine,
  type KnowledgeSourceCheckResult,
  type KnowledgeSourceProbe,
  type KnowledgeSourceTranscription,
  type PendingChange,
  type PlaceNoun,
  type RemovalAsk,
  type SetField,
  type SourceForm,
  type WorkerKind,
} from "../lib/knowledgeSources";
import { miningAppliedLine, miningDefault } from "../lib/decisionMining";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui/Alert";
import { Loading } from "../components/ui/Loading";
import type { ModalProps } from "../components/ui/Modal";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

// The form of a worker subject's connection, fetched when that account is chosen.
const AssignedSourceCreate = lazy(() =>
  import("./AssignedSourceEdit").then((m) => ({ default: m.AssignedSourceCreate })),
);

/** Why Check waits on a tracker form with customer requests: only a restricted place reads
 *  them, and this one is not read as restricted yet. */
export const requestsWait = (noun: PlaceNoun) =>
  `Customer requests are read on a restricted ${noun} only: Check waits until this ${noun} is read as restricted.`;
/** Why Check waits on such a form once reading the place failed, before the read's error. */
export const requestsUnread = (noun: PlaceNoun) =>
  `Customer requests are read on a restricted ${noun} only, and this ${noun} could not be read.`;

interface DialogProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
}

/** What a probe found: the count, or the people a source read by scope reads and the
 *  newest month of the first of them, and up to five titles, then what the caller adds to
 *  the same announcement. */
function ProbeResult({
  probe,
  subject,
  connected = false,
  slack = false,
  transcribe = false,
  before,
  children,
}: {
  probe: KnowledgeSourceProbe;
  /** Who reaches the documents, without the verb ("Reachable: it"); a slack probe's lead. */
  subject: string;
  connected?: boolean;
  /** A slack source's probe: its channels, never documents. */
  slack?: boolean;
  /** A recording source that transcribes a meeting with no transcript from its audio. */
  transcribe?: boolean;
  /** What the review says ahead of the probe: where the copies go and through which account. */
  before?: ReactNode;
  children?: ReactNode;
}) {
  if (slack)
    return (
      <div className="text-sm space-y-1" role="status">
        {before}
        <SlackChannels probe={probe} lead={subject} />
        {children}
      </div>
    );
  return (
    <div className="text-sm space-y-1" role="status">
      {before}
      {!connected ? (
        probeReach(probe, subject).map((line) => <p key={line}>{line}</p>)
      ) : (
        <p>
          {probe.checked
            ? `Access checked for ${probe.checked}${probe.sampled ? " sampled" : ""} ${probe.checked === 1 ? "item" : "items"}. This check does not import documents.`
            : // Another person's source: the server checks the connection, never its owner's items.
              "The owner's connection was accepted. Only the owner's own check reads their items."}
        </p>
      )}
      {!connected && probe.sample.length > 0 && (
        <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Sample documents">
          {probe.sample.map((t, i) => (
            // Titles can repeat, so the position is the key.
            <li key={i} className="break-words">
              {t}
            </li>
          ))}
        </ul>
      )}
      {!connected && missingScopeLine(probe) && <p className="text-xs text-text-muted">{missingScopeLine(probe)}</p>}
      {!connected &&
        missingScopesLines(probe, transcribe).map((line) => (
          <p key={line} className="text-xs text-text-muted">
            {line}
          </p>
        ))}
      {children}
    </div>
  );
}

/** What transcribing the source's audio and video would take, as the probe's answer
 *  projects it, or that it could not be read (`unread`): its lines, a warning as an alert. */
function TranscriptionProjection({
  transcription,
  unread,
}: {
  transcription?: KnowledgeSourceTranscription | null;
  unread?: boolean;
}) {
  return (
    <>
      {transcriptionLines(transcription, unread).map((line) =>
        line.warning ? <Alert key={line.text} state="warning" text={line.text} /> : <p key={line.text}>{line.text}</p>,
      )}
    </>
  );
}

/** What a slack probe found of a new source's channels: each one the token reads, then
 *  what a token without the scopes that name people cannot do. */
function SlackChannels({ probe, lead }: { probe: KnowledgeSourceProbe; lead: string }) {
  const channels = probe.channels ?? [];
  const names = channels.map(channelName);
  const scope = missingScopeLine(probe);
  return (
    <>
      <p>
        {names.length === 1 ? `${lead} ${names[0]}.` : `${lead} ${names.length} channels: ${names.join(", ")}.`} Loom
        reads no message until the source is added.
      </p>
      <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Channels">
        {channels.map((c) => (
          <li key={c.id} className="break-words">
            {channelLabel(c)}
          </li>
        ))}
      </ul>
      {scope && <p className="text-xs text-text-muted">{scope}</p>}
    </>
  );
}

/** A stored slack source's check: each channel's status, with a warning above the list
 *  when any cannot be read. */
function SlackCheck({ result }: { result: KnowledgeSourceCheckResult }) {
  const channels: KnowledgeSourceChannel[] = result.channels ?? [];
  const unread = channels.filter((c) => c.status !== "ok").length;
  const scope = missingScopeLine(result);
  return (
    <div className="text-sm space-y-1" role="status">
      {unread === 0 ? (
        <p>Reachable: {channels.length === 1 ? "1 channel" : `${channels.length} channels`}, all readable.</p>
      ) : (
        <Alert state="warning" text={`${unread} of ${channels.length} channels cannot be read.`} />
      )}
      <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Channels">
        {channels.map((c) => (
          <li key={c.id} className="break-words">
            {unread === 0 ? channelName(c) : `${channelName(c)}: ${CHANNEL_SHORT[c.status] ?? c.status}`}
          </li>
        ))}
      </ul>
      {scope && <p className="text-xs text-text-muted">{scope}</p>}
    </div>
  );
}

/** Who reads, before the first Check. */
export const WHO_READS_BEFORE_CHECK = "Press Check to see who can read this source.";

/** A kind as the form's Kind choice names it. */
function kindChoice(kind: SourceForm["kind"]): string {
  return KIND_OPTIONS.find((o) => o.value === kind)?.label ?? kind;
}

/** What reading a destination's audience again for Add answered. */
export type AudienceConfirmed = { kind: "same" } | { kind: "changed" } | { kind: "failed"; words: string };

/** Where the copies go, when the person chooses it in the dialog. The view that mounts the
 *  dialog owns the pick and its reads; the dialog sends every call to the pick and adds
 *  only to the one its check answered for. */
export interface SourceDestination {
  /** The select and the lines under it. `readers`, when the form decides who reads the
   *  copies (a recording source kept for each meeting's attendees), is said under the select
   *  in place of a namespace's readers. */
  field: (readers?: string) => ReactNode;
  /** The collection or namespace picked; null for none. */
  namespace: string | null;
  title: string;
  noun: PlaceNoun;
  /** Who can see the pick, as the review says it; "" until it is read. */
  who: string;
  /** What the audience read holds: a check answers for one stamp. */
  stamp: string;
  /** The pick's audience is read and the place takes sources. */
  ready: boolean;
  /** The caller administers the pick: only then a shared credential or a recording is theirs to add. */
  admin: boolean;
  /** What My connected account needs on the pick that the caller lacks; "" when nothing is known to be missing. */
  hint: string;
  /** Reads the audience again and compares it with `stamp`. */
  confirm: () => Promise<AudienceConfirmed>;
  /** Moves the focus to the first Retry under the select, else to the select: the line
   *  there says why the pick is not ready. */
  focus: () => void;
  /** The pick an add was sent to and has not answered, which the dialog sets for that long:
   *  whether it holds a source is not known. Null with none. */
  adding: { current: string | null };
  /** Shown in place of the form, with no Check or Add: whether this deployment adds
   *  sources is still read, or it adds none. */
  closed?: ReactNode;
}

type AddSourceProps = DialogProps & {
  label: string;
  /** What the copy calls the place the source is added to. */
  noun: PlaceNoun;
  /** `to`: with a `destination`, where the source was added. `shared`: the stored source's
   *  answer says everyone who can see that place reads the copies. `complete`: false when
   *  the server stored the source without a field the form sent, which the dialog says,
   *  so the caller shows no success. `mining`: the line for the mining switch the server
   *  chose by default (`miningAppliedLine`), a slack add's from its check, whose switch the
   *  add sends; "" when the form sent one other than the default or none was taken. */
  onAdded: (
    name: string,
    to: { namespace: string; title: string } | undefined,
    shared: boolean,
    complete: boolean,
    mining: string,
  ) => void;
  /** A source was assigned to a worker subject. `answered`: the server answered the save;
   *  false when its answer was lost, so the source may or may not be stored. */
  onAssigned?: (name: string, to: { namespace: string; title: string } | undefined, answered: boolean) => void;
  allowShared?: boolean;
  /** The person picks where the copies go; without it the place is fixed to `namespace`. */
  destination?: SourceDestination;
  /** `knowledge.source.list`'s `slack_private_channels`: a slack source may read private
   *  channels of a restricted place. */
  slackPrivateChannels?: boolean;
  /** `knowledge.source.list`'s `slack_private_channel_members`: such a source may keep its
   *  private channels for each channel's members. */
  slackPrivateChannelMembers?: boolean;
  /** `knowledge.source.list`'s `linear_private_team_members`: a tracker source of teams may
   *  keep its private teams for each team's members. With a `destination`, the answer of the
   *  list of the place picked. */
  linearPrivateTeamMembers?: boolean;
  /** The form the dialog opens with, in place of an empty one. */
  seed?: SourceForm;
  /** Opened over another dialog. */
  layer?: ModalProps["layer"];
  /** Opens a second Add a source with this form, for the customer requests of a tracker
   *  source that the place picked does not read; absent where none can be opened. */
  onRouteCustomerRequests?: (form: SourceForm) => void;
  /** Opens the Library's upload for mail exported as files, from a mail source's form;
   *  absent where the page has none. */
  onUploadMail?: () => void;
};

export function AddSourceDialog(props: AddSourceProps) {
  const scope = useStore(actorScope);
  // A pick changes who administers the place, and the form outlives the pick.
  const shared = props.destination ? null : props.allowShared;
  return <SourceRegistration key={JSON.stringify([props.org, props.namespace, shared, scope])} {...props} />;
}

function SourceRegistration({
  open,
  onOpenChange,
  org,
  namespace: openedFrom,
  label,
  noun: openedNoun,
  onAdded,
  onAssigned,
  allowShared: fixedShared = true,
  destination,
  slackPrivateChannels = false,
  slackPrivateChannelMembers = false,
  linearPrivateTeamMembers = false,
  seed,
  layer,
  onRouteCustomerRequests,
  onUploadMail,
}: AddSourceProps) {
  const allowShared = destination ? destination.admin : fixedShared;
  const noun = destination?.noun ?? openedNoun;
  // Every call goes to the pick; with none, no call is sent.
  const namespace = destination ? (destination.namespace ?? "") : openedFrom;
  const whoami = useStore((s) => s.whoami);
  const mounted = useMounted();
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const running = useRef(false);
  const previewRequest = useRef<AbortController | null>(null);
  useEffect(() => () => previewRequest.current?.abort(), []);
  const [form, setForm] = useState<SourceForm>(() => {
    if (seed) return seed;
    const f = emptySourceForm();
    return !allowShared || (whoami?.org === org && canCallOwnConnections(whoami))
      ? { ...f, credentialMode: "connected", inputMode: "links" }
      : f;
  });
  const connected = form.credentialMode === "connected";
  const worker = form.credentialMode === "worker";
  // A worker subject's connection: what is typed for it is held here, so a switch of
  // account and back keeps it, and so is its call in flight, which locks the fields above
  // the form and, while it saves, the dialog.
  const [draft, setDraft] = useState<AssignmentDraft>(emptyAssignmentDraft);
  const [assigning, setAssigning] = useState<"reviewing" | "saving" | null>(null);
  // What a save that left the dialog open said, for the one render after it. A pick that
  // stopped being administered while the save was in flight withdraws the choice in that
  // render, and the dialog then says it in the form's place.
  const [saveSaid, setSaveSaid] = useState<string | null>(null);
  const onAssigning = useCallback((phase: "reviewing" | "saving" | null, said?: string) => {
    setAssigning(phase);
    setSaveSaid(said ?? null);
  }, []);
  // Where the form puts Review and Save.
  const [assignFooter, setAssignFooter] = useState<HTMLSpanElement | null>(null);
  const closed = destination?.closed ?? null;
  // No form, so no account to read for it.
  const account = useSourceAccount(
    org,
    form.kind === "recording" || form.kind === "slack" || form.kind === "github" ? null : form.kind,
    connected && closed === null,
  );
  // A shared source's documents may describe a repository the person reads.
  const repos = useReadableRepos(org, form.credentialMode === "shared");
  // The rule is kept with the check that answered it: null when the server stated none.
  const [checked, setChecked] = useState<{
    fingerprint: string;
    probe: KnowledgeSourceProbe;
    rule: AccessRule | null;
    /** A slack source: the notice to post and its channels as probed. */
    notice: string;
    channels: KnowledgeSourceChannel[];
    /** The mining switch the check took by default, which the notice names, and its line;
     *  null when the form sent one other than the default, or none was taken. */
    mining: boolean | null;
    miningLine: string;
    /** A source with media: what transcribing it would take, or that it could not be read. */
    transcription: KnowledgeSourceTranscription | null;
    transcriptionUnread: boolean;
    /** Another registration of the same upstream already exists in the org. */
    warnings: KnowledgeSourceWarning[];
    /** The Who reads offers; null where the source takes none. */
    paths: PathOffer[] | null;
    /** What the source exposes, its readers and the hash that acknowledges both; null,
     *  null and "" when no offer, and with none the source, needs it. */
    exposure: SourceExposure | null;
    readerCount: number | null;
    ackHash: string;
    /** The `access` the check's body carried: `namespace` when it carried none. */
    access: string;
  } | null>(null);
  // The acknowledgement box, ticked for the check it is held with: a new check clears it.
  const [ackedFor, setAckedFor] = useState<object | null>(null);
  // A refused slack check or add, one line per channel or reason.
  const [refusal, setRefusal] = useState<string[] | null>(null);
  // A refused github check or add: the checklist's lines it reached.
  const [refusedChecks, setRefusedChecks] = useState<KnowledgeSourceCheckLine[] | null>(null);
  // A Check whose form or account changed before it answered is dropped, and says so.
  const [dropped, setDropped] = useState(false);
  // Add could not confirm the audience the check saw on the destination, and added nothing:
  // it found another (`changed`), said under the form, or could not read it (`failed`),
  // said as the dialog's error.
  const [unconfirmed, setUnconfirmed] = useState<"changed" | "failed" | null>(null);
  const audienceChanged = unconfirmed === "changed";
  // The pick, by title, that took the shared credential or the worker subject's connection
  // back: the caller does not administer it. `recording`: the kind went with it. `worker`:
  // the account was the worker subject's connection.
  const [withdrawn, setWithdrawn] = useState<{
    title: string;
    kind: SourceForm["kind"] | null;
    worker: boolean;
  } | null>(null);
  const checkButton = useRef<HTMLSpanElement>(null);
  const [preview, setPreview] = useState<{
    fingerprint: string;
    links: KnowledgeSourceParsedLink[];
    valid: boolean;
  } | null>(null);
  const [busy, setBusy] = useState<"check" | "add" | null>(null);
  const [error, setError] = useState<string | null>(null);
  // A database's id pasted as an excluded data source: its data sources, to put in its place.
  const [database, setDatabase] = useState<{ database: string; dataSources: string[] } | null>(null);
  // The deployment's tier, as a check's answer or a tier refusal named it: a tier of the
  // source's own that differs from it shows the override reason field.
  const [deploymentTier, setDeploymentTier] = useState("");
  // An add an older server stored without some of the fields it was sent: the source
  // exists, so the dialog says what it lacks and offers Close, never Add again.
  const [addedWithout, setAddedWithout] = useState<NotAppliedError | null>(null);
  const set: SetField = (key, value) => {
    // The credential and last error belong to the kind and account mode they were entered for.
    const switched = (key === "kind" && value !== form.kind) || key === "credentialMode";
    if (switched) {
      setError(null);
      setRefusal(null);
      setRefusedChecks(null);
      setWithdrawn(null);
      setDatabase(null);
    }
    // A slack, recording or github statement never outlives what it was given for: the
    // channels, window or notice, or the repositories and the installation.
    setForm((f) => {
      const next = {
        ...f,
        [key]: value,
        ...(switched ? CLEARED_CREDENTIAL : {}),
        // The Who reads pick is one of the check's offers for this kind and account.
        ...(switched ? { access: "" } : {}),
        ...(key === "kind" && sharedOnlyKind(String(value)) ? { credentialMode: "shared" as const } : {}),
      };
      return githubFormChange(f, noticeFormChange(f, next));
    });
  };
  // A pick the caller does not administer withdraws the shared credential, and with it a
  // recording, which has no other account, or the worker subject's connection: the form
  // falls back to their own connected account and keeps its name, its links and what was
  // typed for the worker subject. A save in flight is waited for: its form reports a saved
  // source, and what a save that saved none said stays as the dialog's error.
  const picked = destination?.namespace ?? null;
  const withdrawnOn =
    destination && picked !== null && !allowShared && !connected && assigning !== "saving" ? destination.title : null;
  // A kind that has no other account goes with the shared credential.
  const sharedOnly = sharedOnlyKind(form.kind) ? form.kind : null;
  useEffect(() => {
    if (withdrawnOn === null) return;
    setForm((f) => ({
      ...f,
      kind: sharedOnlyKind(f.kind) ? emptySourceForm().kind : f.kind,
      credentialMode: "connected",
      ...CLEARED_CREDENTIAL,
      access: "",
      membersNotified: false,
    }));
    setError(saveSaid);
    setRefusal(null);
    setWithdrawn({ title: withdrawnOn, kind: sharedOnly, worker });
  }, [withdrawnOn, sharedOnly, worker, saveSaid]);
  // Wherever the choice stays, the form says it itself.
  useEffect(() => {
    if (saveSaid !== null) setSaveSaid(null);
  }, [saveSaid]);
  useEffect(() => {
    // The line belongs to the pick whose audience changed.
    setUnconfirmed(null);
    // Each statement is given for the place picked: the tracker's and the github source's
    // name its readers, and the notice the slack members were told names its title.
    setForm((f) =>
      f.privateTeamsAttested || f.privateAttested || f.membersNotified
        ? { ...f, privateTeamsAttested: false, privateAttested: false, membersNotified: false }
        : f,
    );
  }, [picked]);
  // Once an Add that could not confirm the audience has let go of the buttons, the person
  // goes next to the tracker's statement it cleared, which keeps Check off while the form
  // shows it, else to Check, else to the destination, whose line says why Check is off.
  const focusDestination = destination?.focus;
  useEffect(() => {
    if (unconfirmed === null || busy !== null) return;
    const statement = document.getElementById(PRIVATE_TEAMS_ATTESTED_ID);
    const check = checkButton.current?.querySelector("button");
    if (statement) statement.focus();
    else if (check && !check.disabled) check.focus();
    else focusDestination?.();
  }, [unconfirmed, busy, focusDestination]);
  // A worker subject's connection has no kind and no credential: only the name is the
  // add form's to check, once it holds text.
  const problems = worker ? [sourceNameProblem(form.name)].filter(Boolean) : sourceFormProblems(form);
  const problemsShown = worker ? form.name !== "" : sourceFormTouched(form);
  // The dialog's key resets it for another caller or place; this covers the form, the
  // account, and the picked destination with the audience read on it.
  const fingerprint = JSON.stringify([
    sourceFormFingerprint(form),
    connected ? account.stamp : "shared",
    ...(destination ? [destination.namespace, destination.stamp] : []),
  ]);
  const destinationReady = !destination || (destination.namespace !== null && destination.ready);
  const accountReady = !connected || account.ready;
  const currentFingerprint = useRef(fingerprint);
  currentFingerprint.current = fingerprint;
  // A tracker source of teams sends its items, as the form shows no links field for it.
  const usesLinks =
    form.inputMode === "links" && !sharedOnlyKind(form.kind) && !notionWorkspace(form) && !linearTeams(form);
  const previewReady = !usesLinks || (preview?.fingerprint === fingerprint && preview.valid);
  // The check answered for the form, account and destination as they are now.
  const answered =
    checked !== null && checked.fingerprint === fingerprint && accountReady && previewReady && destinationReady;
  // The Who reads pick among the check's offers, and whether it, or with no offers the
  // source itself, needs the acknowledgement panel.
  const offers = checked?.paths ?? null;
  const pick = offers?.find((o) => o.access === form.access) ?? null;
  const panel = checked !== null && (offers ? pick?.needs_ack === true : checked.ackHash !== "");
  const acked = ackedFor !== null && ackedFor === checked;
  // The rule lines word the pick: the answer's own when the check sent it, else that rule
  // with the pick's policy and no limits, which only narrow who reads.
  const pickedPolicy = checked && form.access && form.access !== checked.access ? PATH_POLICY[form.access] : "";
  const rule = accessRuleWords(
    pickedPolicy && checked?.rule ? { ...checked.rule, reader_policy: pickedPolicy, limits: [] } : checked?.rule,
    noun,
  );
  // Add also needs the answer to state who reads the copies, in a policy this dashboard
  // words, a pick among its offers, and the acknowledgement a pick that needs it takes.
  const passed = answered && rule.stated && (!offers || pick !== null) && (!panel || acked);
  // A slack source also needs the person's statement that each channel's members were
  // told, given for the notice this check answered; one that follows channels by name and
  // names none needs none, as nothing of a followed channel is read before its notice is
  // confirmed.
  const slack = form.kind === "slack";
  const followOnly = slackFollowOnly(form);
  // Private channels: offered on a place the deployment allows them on, the one picked or
  // the one fixed, once `namespace.get` answers it restricted; namespace access also needs
  // the audience statement. A tracker source of teams reads customer requests on a
  // restricted place alone.
  const {
    classification,
    error: classificationError,
    retry: readClassification,
  } = useClassification(
    org,
    namespace,
    namespace !== "" && form.credentialMode === "shared" && ((slackPrivateChannels && slack) || linearTeams(form)),
    noun,
  );
  const privateOffered = slack && classification === "restricted";
  const restricted = classification === "restricted";
  // A place read as standard drops customer requests. While the place is unread, or its
  // read failed, they stay out of sight and Check waits: none is sent where none is shown.
  // A failed read says why, with Retry.
  const standard = classification === "standard";
  useEffect(() => {
    if (standard && form.linearInclude.includes("customer_requests"))
      setForm((f) => ({ ...f, linearInclude: f.linearInclude.filter((d) => d !== "customer_requests") }));
  }, [standard, form.linearInclude]);
  const requestsUnplaced = linearTeams(form) && form.linearInclude.includes("customer_requests") && !restricted;
  useEffect(() => {
    if (!privateOffered && (form.privateChannels !== "" || form.audienceAttested))
      setForm((f) => noticeFormChange(f, { ...f, privateChannels: "", audienceAttested: false }));
  }, [privateOffered, form.privateChannels, form.audienceAttested]);
  // Member access to a tracker's private teams, or to a chat source's private channels, goes
  // with the list that offered it.
  useEffect(() => {
    if (!linearPrivateTeamMembers && form.privateTeams === "members") setForm((f) => ({ ...f, privateTeams: "" }));
  }, [linearPrivateTeamMembers, form.privateTeams]);
  useEffect(() => {
    if (!slackPrivateChannelMembers && form.privateChannels === "members")
      setForm((f) => noticeFormChange(f, { ...f, privateChannels: "" }));
  }, [slackPrivateChannelMembers, form.privateChannels]);
  const audience = form.privateChannels !== "namespace" || form.audienceAttested;
  // A recording source read by scope needs the statement that its notice was given.
  const participantsNotice = needsParticipantsNotice(form);
  const attested =
    (!slack || ((followOnly || (form.membersNotified && !!checked?.notice)) && audience)) &&
    (!participantsNotice || (form.participantsNotified && !!checked?.notice));
  // A github source: the checklist this check answered, and the person's statement for the
  // private repositories it found, which Add waits for.
  const github = form.kind === "github";
  const lines = github && checked && answered ? checkLines(checked.probe) : null;
  const privateAsked = !!lines?.some((l) => l.name === "private_repositories" && l.outcome === "attention");
  const privateOk = !privateAsked || form.privateAttested;

  // After an add that asked to delete what Zoom deleted: the source read back, and a note
  // when it does not, after the dialog closed. A failed read says nothing.
  const followStoreRead = async (name: string) => {
    try {
      const d = await inspectKnowledgeSource({ org, namespace }, name);
      if (d.follow_store !== true) toast(STORE_WORDS.notApplied, "info");
    } catch {
      // the row shows the source as it is
    }
  };

  const run = async (dryRun: boolean) => {
    // An add reads every account but the connected one as a shared credential: nothing of
    // a worker subject's connection is sent as one.
    if (worker) return;
    if (!current() || running.current || problems.length || !accountReady || !destinationReady || requestsUnplaced)
      return;
    if (!dryRun && (!passed || !attested || !privateOk)) return;
    running.current = true;
    setBusy(dryRun ? "check" : "add");
    setError(null);
    setRefusal(null);
    setDatabase(null);
    setRefusedChecks(null);
    setDropped(false);
    setUnconfirmed(null);
    const controller = new AbortController();
    if (dryRun) {
      setChecked(null);
      setPreview(null);
    }
    try {
      if (!dryRun && destination) {
        // Who can see the destination is read again: the source is added only where the
        // audience is the one the check and its review described, which the fingerprint
        // that passed holds as the destination's stamp.
        const audience = await destination.confirm();
        if (!current()) return;
        if (audience.kind !== "same") {
          setChecked(null);
          // The tracker's and the github source's statements were given for the readers the
          // check listed, which this read did not confirm: they are given again. The slack
          // notice names the title, which did not change.
          setForm((f) =>
            f.privateTeamsAttested || f.privateAttested
              ? { ...f, privateTeamsAttested: false, privateAttested: false }
              : f,
          );
          setUnconfirmed(audience.kind);
          if (audience.kind === "failed") setError(audience.words);
          return;
        }
      }
      if (dryRun && usesLinks) {
        const selected = sourceLinks(form.links);
        previewRequest.current = controller;
        const parsed = await parseKnowledgeSourceLinks({ org, namespace }, selected, { signal: controller.signal });
        if (!current()) return;
        if (currentFingerprint.current !== fingerprint) {
          setDropped(true);
          return;
        }
        const { matches, problems } = validateSourceLinkPreview(parsed.links, form.kind, selected);
        if (matches) setPreview({ fingerprint, links: parsed.links, valid: problems.length === 0 });
        if (problems.length) {
          setError(problems.join(" "));
          return;
        }
      }
      // A slack add sends the switch its notice names, the default the check took: a
      // replica that defaults otherwise then stores the one the members were told of. One
      // that follows channels alone posts no notice before each channel waits.
      const carried = !dryRun && slack && !followOnly && checked?.mining != null ? checked : null;
      const sent: SourceForm = carried ? { ...form, mineDecisions: carried.mining ? "on" : "off" } : form;
      // Sent from here: until it answers, whether this pick holds a source is not known.
      if (!dryRun && destination) destination.adding.current = namespace;
      const ack = !dryRun && panel && acked && checked ? checked.ackHash : undefined;
      const out = await addKnowledgeSource({ org, namespace }, sent, dryRun, ack);
      if (!current()) return;
      if (out.tier_check) setDeploymentTier(out.tier_check.deployment_tier);
      if (dryRun && currentFingerprint.current !== fingerprint) {
        setDropped(true);
        return;
      }
      if (dryRun) {
        // A recording source's Who reads is its audience, chosen in the form: an older
        // server's offers for it are not a second choice.
        const paths = out.paths?.length && form.kind !== "recording" ? out.paths : null;
        setChecked({
          fingerprint,
          probe: out.probe,
          rule: out.access_rule ?? null,
          notice: out.notice ?? "",
          channels: out.channels ?? out.probe.channels ?? [],
          mining: miningDefault(out),
          miningLine: miningAppliedLine(out),
          transcription: out.transcription ?? null,
          transcriptionUnread: out.transcription_unread ?? false,
          warnings: registeredWarnings(out.warnings),
          paths,
          exposure: out.exposure ?? null,
          readerCount: out.reader_count ?? null,
          ackHash: out.ack_hash ?? "",
          access: form.access && form.access !== "namespace" ? form.access : "namespace",
        });
        // A lone offer is picked; a pick the offers no longer hold is cleared.
        setForm((f) => {
          const access =
            paths?.length === 1 ? paths[0].access : paths?.some((o) => o.access === f.access) ? f.access : "";
          return access === f.access ? f : { ...f, access };
        });
      } else {
        const shared = out.access_rule?.reader_policy === "collection_wide";
        // A server a release behind adds the source without the fields it does not read.
        const missed = notApplied(out, [...sourceAddSent(sent), ...(ack ? ["collection_wide_ack"] : [])]);
        const to = destination ? { namespace, title: destination.title } : undefined;
        onAdded(out.name, to, shared, missed.length === 0, carried?.miningLine ?? miningAppliedLine(out));
        // It also drops `retention.follow_store` without naming it (the key is nested): the
        // reloaded source says whether it follows Zoom's deletions.
        if (!missed.includes("retention") && formFollowStore(form)) void followStoreRead(out.name);
        if (missed.length) {
          // A source kept without its retention or its links switch holds what the person
          // asked to delete or keep private: a failure, not a warning.
          setAddedWithout(
            new NotAppliedError("knowledge.source.add", missed, {
              // A source stored wider than asked is a failure too.
              governance:
                missed.includes("retention") || missed.includes("recording_links") || missed.includes("access"),
              stored: "Added",
              labels: SOURCE_FIELD_LABELS,
              then: SOURCE_FIELD_THEN,
            }),
          );
          return;
        }
        onOpenChange(false);
      }
    } catch (e) {
      if (!current()) return;
      if (dryRun && currentFingerprint.current !== fingerprint) {
        setDropped(true);
        return;
      }
      // A refused add preserves the draft; it never switches account or content.
      if (dryRun) setChecked(null);
      const channelLines = slack ? slackRefusalLines(e) : null;
      const pasted = notionWorkspace(form) ? databaseNotDataSource(e) : null;
      const said = form.kind === "recording" ? recordingRefusal(e, form) : null;
      // A tier that differs from the deployment's: the alert names both tiers, and the
      // override reason field, or the line for a person who is no admin, shows.
      const tiers = tierRefusal(e);
      if (tiers) setDeploymentTier(tiers.deploymentTier);
      if (channelLines) setRefusal(channelLines);
      else if (pasted) setDatabase(pasted);
      else setError(tiers?.text ?? said ?? humanizeError(e));
      if (github) setRefusedChecks(checkLines(e));
    } finally {
      running.current = false;
      if (!dryRun && destination) destination.adding.current = null;
      if (previewRequest.current === controller) previewRequest.current = null;
      if (mounted.current) setBusy(null);
    }
  };

  const title = destination ? "Add a document source" : `Add a document source · ${label}`;
  if (addedWithout !== null)
    return (
      <DialogFrame
        open={open}
        onOpenChange={onOpenChange}
        layer={layer}
        width={560}
        title={title}
        footer={<CancelButton label="Close" />}
      >
        {addedWithout.governance ? (
          <ErrorNote>{addedWithout.message}</ErrorNote>
        ) : (
          <Alert role="status" state="warning" text={addedWithout.message} />
        )}
      </DialogFrame>
    );

  // The same frame as the form, so the dialog stays open, with its opener, when the form shows.
  if (closed !== null)
    return (
      <DialogFrame
        open={open}
        onOpenChange={onOpenChange}
        layer={layer}
        width={560}
        title="Add a document source"
        footer={<CancelButton label="Close" />}
      >
        {closed}
      </DialogFrame>
    );

  return (
    <DialogFrame
      open={open}
      onOpenChange={(v) => {
        // A pending Add or Save cannot be dismissed: its answer reports the stored source.
        if (v || (busy !== "add" && assigning !== "saving")) onOpenChange(v);
      }}
      layer={layer}
      width={560}
      title={title}
      description={
        worker
          ? ASSIGN_WORDS.about
          : connected
            ? "Choose your account and the content to keep in this destination."
            : slack && form.privateChannels
              ? SLACK_PRIVATE_ABOUT
              : form.kind === "recording"
                ? recordingAbout(form.recordingScope)
                : KIND_FORM[form.kind].about
      }
      footer={
        worker ? (
          <>
            <CancelButton disabled={assigning === "saving"} />
            <span key="assign" ref={setAssignFooter} className="contents" />
          </>
        ) : (
          <>
            <CancelButton disabled={busy === "add"} />
            <span ref={checkButton} className="contents">
              <Button
                type="secondary"
                htmlType="button"
                loading={busy === "check"}
                disabled={
                  busy !== null || problems.length > 0 || !accountReady || !destinationReady || requestsUnplaced
                }
                onClick={() => void run(true)}
              >
                Check
              </Button>
            </span>
            <Button
              type="primary"
              htmlType="button"
              loading={busy === "add"}
              // run() refuses while the form has a problem; the check's fingerprint reads the
              // body sent, which can stay the same while a field shows one.
              disabled={busy !== null || problems.length > 0 || !passed || !attested || !privateOk}
              onClick={() => void run(false)}
            >
              Add source
            </Button>
          </>
        )
      }
    >
      <SourceRegistrationFields
        form={form}
        set={set}
        label={label}
        noun={noun}
        account={account}
        busy={busy !== null || assigning !== null}
        allowShared={allowShared}
        destination={destination}
        repos={repos}
        restricted={restricted}
        teamMembers={linearPrivateTeamMembers}
        onRouteCustomerRequests={onRouteCustomerRequests && (() => onRouteCustomerRequests(customerRequestsForm(form)))}
        deploymentTier={deploymentTier}
        slackPrivate={
          <SlackPrivateChannels
            form={form}
            set={set}
            namespace={namespace}
            title={destination?.title ?? label}
            classification={classification}
            members={slackPrivateChannelMembers}
          />
        }
      />
      {worker && (
        <Suspense fallback={<Loading layout="inline" label="Loading the form" />}>
          <AssignedSourceCreate
            org={org}
            namespace={namespace}
            name={form.name}
            noun={noun}
            draft={draft}
            onDraft={setDraft}
            destination={destination}
            destinationReady={destinationReady}
            phase={assigning}
            onPhase={onAssigning}
            footer={assignFooter}
            onAssigned={onAssigned}
            onOpenChange={onOpenChange}
            onUploadMail={onUploadMail}
          />
        </Suspense>
      )}
      {withdrawn !== null && (
        <p className="text-xs text-text-muted" role="status">
          {withdrawn.worker
            ? ASSIGN_WORDS.withdrawn(withdrawn.title)
            : `Only an admin of ${withdrawn.title} adds a source with a shared credential there${
                withdrawn.kind
                  ? `, the only account for ${kindChoice(withdrawn.kind)}: the kind is now ${kindChoice(emptySourceForm().kind)}, `
                  : ": "
              }the account is now My connected account, and the typed credential was cleared.`}
        </p>
      )}
      {destination && picked === null && (
        <p className="text-xs text-text-muted" role="status">
          Pick where the copies go.
        </p>
      )}
      {requestsUnplaced &&
        (!destination || picked !== null) &&
        (classificationError === null ? (
          <p className="text-xs text-text-muted" role="status">
            {requestsWait(noun)}
          </p>
        ) : (
          <div className="flex flex-wrap items-center gap-x-2 text-xs text-text-muted">
            <p role="status">{`${requestsUnread(noun)} ${classificationError}`}</p>
            <Button type="empty" htmlType="button" onClick={readClassification}>
              Retry
            </Button>
          </div>
        ))}
      {problems.length > 0 && problemsShown && (
        <ul
          className="text-xs text-text-muted list-disc pl-5"
          aria-label={worker ? ASSIGN_WORDS.beforeReviewing : "Before checking"}
        >
          {problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      {/* Nothing of a check is shown under a worker subject's connection, which has none. */}
      {!worker && checked && answered && (
        <ProbeResult
          connected={connected}
          slack={slack}
          transcribe={form.kind === "recording" && form.recordingTranscribe}
          probe={slack ? { ...checked.probe, channels: checked.channels } : checked.probe}
          subject={
            slack
              ? KIND_FORM.slack.reads
              : `${linearTeams(form) ? "The credential reads the teams" : KIND_FORM[form.kind].reads}: ${normalisedName(form.name)}`
          }
          before={
            destination && (
              <>
                <p>
                  Destination: <strong>{destination.title}</strong>
                </p>
                <p>{attendeesOnly(form) ? ATTENDEES_READ : destination.who}</p>
                <p>
                  Account: {connected ? account.entry?.account_email || "My connected account" : "Shared credential"}
                </p>
              </>
            )
          }
        >
          {/* Who would read the copies, as this check's answer states it. */}
          {rule.stated && destination && <p>Of the people who can see {destination.title}:</p>}
          {rule.stated &&
            [rule.policy, ...rule.limits, rule.later].filter(Boolean).map((line) => <p key={line}>{line}</p>)}
          <TranscriptionProjection transcription={checked.transcription} unread={checked.transcriptionUnread} />
        </ProbeResult>
      )}
      {/* Who reads: before a check, what it will offer; after one, its offers. A recording
          source chooses it in its fields. */}
      {!worker && form.credentialMode === "shared" && form.kind !== "recording" && !(checked && answered) && (
        <p>{WHO_READS_BEFORE_CHECK}</p>
      )}
      {!worker && checked && answered && offers && (
        <ChoiceGroup
          label="Who reads"
          value={form.access}
          onChange={(access) => setForm((f) => ({ ...f, access }))}
          options={offers.map((o) => ({ value: o.access, label: pathWord(o) }))}
        />
      )}
      {!worker && checked && answered && panel && (
        <AcknowledgementPanel
          exposure={checked.exposure}
          readerCount={checked.readerCount}
          noun={noun}
          checked={acked}
          onChange={(v) => setAckedFor(v ? checked : null)}
          kind={form.kind}
        />
      )}
      {/* Another source already reads this upstream: the add goes ahead, with a reason. */}
      {!worker && checked && answered && checked.warnings.length > 0 && (
        <div className="space-y-2">
          {checked.warnings.map((w) => (
            <Alert key={w.message} state="warning" text={w.message} />
          ))}
          {!connected && (
            <div>
              <TextField
                id="ksrc-duplicate-reason"
                label={DUPLICATE_REASON_LABEL}
                value={form.duplicateReason}
                maxLength={DUPLICATE_REASON_CHARS}
                disabled={busy !== null}
                onChange={(v) => set("duplicateReason", v)}
                aria-describedby="ksrc-duplicate-reason-help"
              />
              <p id="ksrc-duplicate-reason-help" className="mt-1 text-xs text-text-muted">
                {DUPLICATE_REASON_HINT}
              </p>
            </div>
          )}
        </div>
      )}
      {/* A refused add's checklist replaces the one of the check before it. */}
      {!worker && <SourceChecklist lines={refusedChecks ?? lines} />}
      {/* The statement a github source's private repositories need, for this check's. */}
      {!worker && privateAsked && checked && (
        <Checkbox
          label={privateRepositoriesLabel(privateRepositories(checked.probe))}
          checked={form.privateAttested}
          disabled={busy !== null}
          onCheckedChange={(v) => set("privateAttested", v === true)}
        />
      )}
      {/* The notice to post and the statement that it was, for the form this check passed. */}
      {!worker && slack && !followOnly && checked && answered && rule.stated && (
        <SlackAttestation
          notice={checked.notice}
          names={checked.channels.map(channelName)}
          contact={form.contact}
          days={Number(form.backfillDays)}
          checked={form.membersNotified}
          onChange={(v) => set("membersNotified", v)}
          disabled={busy !== null}
        />
      )}
      {!worker && participantsNotice && checked && answered && rule.stated && (
        <RecordingAttestation
          notice={checked.notice}
          checked={form.participantsNotified}
          onChange={(v) => set("participantsNotified", v)}
          disabled={busy !== null}
        />
      )}
      {!worker && answered && !rule.stated && (
        <p className="text-xs text-text-muted" role="status">
          This server did not say who can read the copies, so the source cannot be added yet. Check again in a moment.
        </p>
      )}
      {!worker && audienceChanged && destination && (
        <p className="text-xs text-text-muted" role="status">
          Who can see {destination.title} changed since the check. Nothing was added: check again.
        </p>
      )}
      {/* A pick that left the list took its check with it: the destination says so. */}
      {!worker && (!destination || picked !== null) && ((checked && !answered) || (dropped && !checked)) && (
        <p className="text-xs text-text-muted" role="status">
          {!accountReady
            ? account.expired
              ? "Your session ended: sign in again, then check again."
              : "Your account could not be confirmed: refresh it, then check again."
            : destination
              ? "The account, destination or form changed since the check: check again."
              : "The account or form changed since the check: check again."}
        </p>
      )}
      {!worker && preview?.fingerprint === fingerprint && (
        <SourceLinkPreview links={preview.links} expectedKind={form.kind} />
      )}
      {refusal && <SlackRefusal lines={refusal} />}
      {database && (
        <DatabaseRefusal
          refusal={database}
          onReplace={() => {
            set(
              "excludedDataSources",
              replaceDatabaseRow(form.excludedDataSources, database.database, database.dataSources),
            );
            setDatabase(null);
          }}
        />
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function CheckSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  connected = false,
  kind = "",
}: DialogProps & { name: string; connected?: boolean; kind?: string }) {
  const [result, setResult] = useState<KnowledgeSourceCheckResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      setResult(null);
      setError(null);
      try {
        const r = await checkKnowledgeSource({ org, namespace }, name, { signal });
        if (live()) setResult(r);
      } catch (e) {
        if (live()) setError(humanizeError(e));
      }
    },
    [org, namespace, name, nonce],
  );
  const running = result === null && error === null;
  const lines = checkLines(result);
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Check ${name}`}
      description="Checks access to this source; nothing is imported."
      footer={
        <>
          <CancelButton label="Close" />
          <Button type="secondary" htmlType="button" disabled={running} onClick={() => setNonce((n) => n + 1)}>
            Check again
          </Button>
        </>
      }
    >
      {running && <Loading layout="inline" label="Checking the source" />}
      {result?.reachable &&
        (kind === "slack" ? (
          <SlackCheck result={result} />
        ) : (
          <ProbeResult connected={connected} probe={result} subject="Reachable: it">
            <TranscriptionProjection transcription={result.transcription} unread={result.transcription_unread} />
          </ProbeResult>
        ))}
      {result && !result.reachable && <Alert state="warning" text={result.summary || "The source is unreachable."} />}
      {/* A github source's checklist, reached or refused. */}
      <SourceChecklist lines={lines} />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A refused refresh in words. `SOURCE_WORKER_OWNED` on a worker source is the answer of a
 *  replica that does not refresh one yet; any other refusal keeps the server's words. */
function workerSourceError(e: unknown, worker: WorkerKind | null): string {
  return worker && e instanceof ApiError && e.code === "SOURCE_WORKER_OWNED"
    ? WORKER_CONTROL_UNSERVED
    : humanizeError(e);
}

export function SyncNowDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  worker = null,
  onRequested,
  layer,
}: DialogProps & {
  name: string;
  /** The kind of a worker source: a worker subject syncs an assigned one, and a source
   *  worker's registration has no listing, so the server ignores `full` for it. */
  worker?: WorkerKind | null;
  onRequested: () => void;
  /** `confirm` where it opens over the source's details. */
  layer?: ModalProps["layer"];
}) {
  const [full, setFull] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const listed = worker !== "registered";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await syncKnowledgeSourceNow({ org, namespace }, name, listed && full);
      // The answer's word for a worker source's copies follows the start.
      toast([syncRequestWords(out, worker), copiesWords(out)].filter(Boolean).join(" "), "ok");
      onRequested();
      onOpenChange(false);
    } catch (e) {
      setError(workerSourceError(e, worker));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      layer={layer}
      width={460}
      title={`Sync ${name} now`}
      // A registration's request waits for its turn in the pass and moves it ahead of no other.
      description={
        listed
          ? "Records a request: this source is the next one Loom syncs. Nothing is fetched while you wait."
          : "Records a request: Loom reads every selected resource again at this source's next turn. Nothing is fetched while you wait."
      }
      footer={
        <>
          <CancelButton />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            Request sync
          </Button>
        </>
      }
    >
      {listed && (
        <Checkbox
          label="List every document, not only those changed since the last sync"
          checked={full}
          onCheckedChange={(v) => setFull(v === true)}
        />
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A refused acceptance in words. The server takes one only from the subject that
 *  assigned the source and from a platform admin, and says so by its code. Any other
 *  refusal ends "Nothing was changed." when the request cannot have been recorded: a lost
 *  connection, a timeout and a failure the server did not mark retryable keep their own
 *  warning and claim nothing, and the unserved sentence already begins "Not changed:". */
function acceptAbsentError(e: unknown, managedBy: string): string {
  const code = e instanceof ApiError ? e.code : "";
  if (code === "SOURCE_MANAGED_BY_REGISTRANT") return `${acceptAbsentOnly(managedBy)} ${NOTHING_CHANGED}`;
  const words = workerSourceError(e, "assigned");
  return writeWarning(e) || code === "SOURCE_WORKER_OWNED" ? words : `${words} ${NOTHING_CHANGED}`;
}

/** Accepts the loss of the copies an assigned source's held retirement keeps: a request
 *  for a full sync that retires every copy the source no longer lists. It names how many
 *  copies go, as the list row counted them when the dialog opened, and sends once per
 *  press. */
export function AcceptAbsentDialog({
  open,
  onOpenChange,
  org,
  namespace,
  source,
  onRequested,
}: DialogProps & {
  /** The assigned source's list entry. */
  source: KnowledgeSource;
  /** The server recorded a request: the list is read again. */
  onRequested: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The server that answered did not read the acceptance and recorded a plain full request.
  const [ignored, setIgnored] = useState(false);
  const { name } = source;
  const submit = async () => {
    setBusy(true);
    setError(null);
    setIgnored(false);
    try {
      const out = await syncKnowledgeSourceNow({ org, namespace }, name, true, true);
      // A server a release behind retires nothing: no success is reported, and the row is
      // read again for the request it did record.
      const accepted = !out.ignored_args?.includes("accept_absent");
      if (accepted) toast(acceptAbsentRequested(name), "ok");
      else setIgnored(true);
      onRequested();
      if (accepted) onOpenChange(false);
    } catch (e) {
      setError(acceptAbsentError(e, source.managed_by ?? ""));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={acceptAbsentTitle(source.sync)}
      description={acceptAbsentDescription(name, source.sync)}
      footer={
        <>
          <CancelButton />
          <Button type="danger" htmlType="button" loading={busy} onClick={() => void submit()}>
            {ACCEPT_ABSENT_SUBMIT}
          </Button>
        </>
      }
    >
      {ignored && <Alert role="alert" state="warning" text={ACCEPT_ABSENT_IGNORED} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function RotateSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  kind,
  onRotated,
}: DialogProps & { name: string; kind: string; onRotated: () => void }) {
  const [credential, setCredential] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await rotateKnowledgeSource({ org, namespace }, name, credential.trim());
      onRotated();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Rotate the credential · ${name}`}
      description="The new key is checked against the source before it replaces the old one; a key that fails changes nothing."
      footer={
        <>
          <CancelButton />
          <Button
            type="primary"
            htmlType="button"
            loading={busy}
            disabled={!credential.trim()}
            onClick={() => void submit()}
          >
            Rotate
          </Button>
        </>
      }
    >
      <PasswordField
        label={rotateCredentialLabel(kind)}
        value={credential}
        autoComplete="new-password"
        onChange={setCredential}
        autoFocus
      />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** What retiring a rolling source does: its terms keep no copy once it is removed. */
export const ROLLING_RETIRE_DESCRIPTION =
  "Loom stops pulling from the source, clears any credential it stored and deletes every copy it wrote for good: its terms keep no copy once it is removed. This cannot be undone.";

export function RetireSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  enabled,
  access,
  worker = null,
  documentsOnHold,
  retentionDays = 0,
  pendingChanges = [],
  removalPurges = false,
  onRetired,
}: DialogProps & {
  name: string;
  enabled: boolean;
  access: KnowledgeSource["access"];
  /** The kind of a worker source: its copies always go with it, whatever the request asks. */
  worker?: WorkerKind | null;
  /** Its documents a legal hold preserves that the caller reads, as the list answers a
   *  namespace admin; absent for anyone else and when the count could not be read. */
  documentsOnHold?: number | null;
  /** Its retention and the changes that delete its documents once their hour has passed,
   *  as the list answers them: retiring it without its documents ends both. */
  retentionDays?: number;
  pendingChanges?: readonly PendingChange[];
  /** A rolling source's removal deletes every copy it wrote for good, as its entry says
   *  (`removal_purges`): its terms keep none once it is removed. */
  removalPurges?: boolean;
  onRetired: () => void;
}) {
  const [typed, setTyped] = useState("");
  // Whether its documents are removed for good too, and why and who asked.
  const [forGood, setForGood] = useState(false);
  const [asked, setAsked] = useState<RemovalAsk>(FIRST_ASK);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A mirrored or worker source's copies go with it either way, restorably without
  // `forGood`; a namespace source's stay unless they are removed for good.
  const always = access === "mirrored" || worker !== null || removalPurges;
  const retireDocuments = always || forGood;
  // What retiring its documents does to the decisions mined from them, read as it opens; a
  // failed read says nothing of them, and counts the server did not make for the caller
  // (`counts_withheld`) are said to be uncounted rather than read as zeros.
  const [decisions, setDecisions] = useState("");
  useAbortableEffect(
    async (signal, live) => {
      if (!open) return;
      const got = await inspectKnowledgeSource({ org, namespace }, name, { signal }).catch(() => null);
      if (live()) setDecisions(retireEffects(got?.decisions, got?.counts_withheld === true));
    },
    [open, org, namespace, name],
  );
  const description = removalPurges
    ? ROLLING_RETIRE_DESCRIPTION
    : worker === "assigned"
      ? "Loom stops syncing this source and removes the copies it wrote. Every reader of the namespace reads them until then."
      : worker === "registered"
        ? "Loom stops reading this source. Its stored copies, which only its owner reads, are removed."
        : access === "mirrored"
          ? `Loom stops pulling from this source. Mirrored copies are always queued for retirement. Only this source's imported copies are retired over future sync passes${enabled ? "." : "; retirement waits until sync is on."}`
          : access === "namespace"
            ? "Loom stops pulling from the source and clears any credential it stored. The documents it wrote stay unless you remove them for good."
            : "Loom stops pulling from this source. Its stored access mode is one this dashboard does not know: imported copies may be retired even if you leave the removal unchecked.";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await removeKnowledgeSource({ org, namespace }, name, typed.trim(), forGood ? asked : null);
      // A worker source's answer words its copies; an answer without the word, as of any
      // other source, keeps the sentence its kind and access give. A source assigned with
      // namespace access answers the copies still live, which says more than `retiring`,
      // unless it withholds the count (`documents_withheld`); a mirrored one's copies are
      // only queued for the mirror, so its answer counts none.
      const inNamespace = worker === "assigned" && access === "namespace";
      const said = inNamespace && out.copies === "retiring" && !out.documents_withheld ? "" : copiesWords(out);
      // A server a release behind retires the documents restorably: never said to be gone.
      const behind = forGood && notApplied(out, ["reason", "requester"]).length > 0;
      const retired = behind
        ? notRemovedForGoodMessage(name)
        : forGood
          ? removedForGoodMessage(name, out)
          : said
            ? `Retired ${name}. ${said}`
            : retiredMessage(name, out.documents_pending, enabled, access, inNamespace);
      toast(
        withKept(retired, out.documents_on_hold ?? 0, documentsOnHold != null, out.documents_withheld === true),
        behind ? "error" : "ok",
      );
      onRetired();
      onOpenChange(false);
    } catch (e) {
      setError(isRequesterInvalid(e) ? REMOVAL_WORDS.requesterInvalid : humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Retire ${name}?`}
      description={description}
      footer={
        <>
          <CancelButton />
          <Button
            type="danger"
            htmlType="button"
            loading={busy}
            disabled={typed.trim() !== name}
            onClick={() => void submit()}
          >
            {removalPurges ? "Retire and delete copies" : "Retire source"}
          </Button>
        </>
      }
    >
      {/* A worker source's copies go with it, as its kind says above, and a rolling
          source's are deleted for good whatever the request asks. */}
      {worker === null && !removalPurges && (
        <Checkbox label={REMOVAL_WORDS.forGood} checked={forGood} onCheckedChange={(v) => setForGood(v === true)} />
      )}
      {forGood && (
        <>
          <p className="text-sm text-text-muted">{REMOVAL_WORDS.forGoodBody}</p>
          <RemovalAskFields value={asked} onChange={setAsked} disabled={busy} />
        </>
      )}
      {/* What a restorable retirement does to the decisions; a removal for good, or a rolling
          source's purge, restores nothing. */}
      {retireDocuments && !forGood && !removalPurges && decisions && (
        <p className="text-sm text-text-muted">{decisions}</p>
      )}
      {/* The documents stay: the retention that would have deleted them ends with the source. */}
      {!retireDocuments &&
        retireRetentionLines(retentionDays, pendingChanges).map((line) => (
          <p key={line} className="text-sm text-text-muted">
            {line}
          </p>
        ))}
      <TextField
        label={
          <>
            Type <span className="font-mono">{name}</span> to confirm
          </>
        }
        value={typed}
        autoComplete="off"
        onChange={setTyped}
        autoFocus
      />
      {retireDocuments && documentsOnHold != null && documentsOnHold > 0 && (
        <Alert
          state="warning"
          text={`${documentsOnHold.toLocaleString()} ${documentsOnHold === 1 ? "document is" : "documents are"} on legal hold; ${documentsOnHold === 1 ? "it stays" : "they stay"} until the hold is released.`}
        />
      )}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** A retirement's message, then the documents a legal hold keeps. An answer that
 *  withholds its counts (`documents_withheld`) answers 0 however many a hold keeps, so the
 *  message says they stay uncounted, in words every caller may read, rather than let the
 *  retirement read as taking every copy. An answer that counts them names the hold only
 *  where the list showed the held count (`holdsShown`), and otherwise says a namespace
 *  admin preserves them. */
function withKept(said: string, held: number, holdsShown: boolean, withheld: boolean): string {
  const end = said.endsWith(".") ? "" : ".";
  if (withheld) return `${said}${end} Documents a namespace admin preserves stay; their count is not shown.`;
  if (held <= 0) return said;
  const what = `${held.toLocaleString()} ${held === 1 ? "document" : "documents"}`;
  const by = holdsShown ? "on legal hold" : "preserved by a namespace admin";
  return `${said}${end} ${what} ${by} ${held === 1 ? "stays" : "stay"}.`;
}
