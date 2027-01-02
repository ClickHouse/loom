// The `knowledge.source.*` client, imported from here rather than through the `api.ts`
// barrel (as `api/tasks.ts`): a re-export there adds bytes to the boot chunk, and only the
// repository card's Sources facet and its dialogs call these.
import { longSignal, post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type { AudienceAdmission, AudienceEnrolmentSent } from "../lib/audienceAdmission";
import type {
  AccessRule,
  CapabilityKey,
  DependencyHold,
  EffectiveRetention,
  FailedCounts,
  FailureClass,
  HeldAnswer,
  KnowledgeSourceAddResult,
  KnowledgeSourceChannel,
  KnowledgeSourceCheckResult,
  KnowledgeSourceDetail,
  KnowledgeSourceExcludeResult,
  KnowledgeSourceKindOptions,
  KnowledgeSourceList,
  KnowledgeSourcePauseResult,
  KnowledgeSourceProbe,
  KnowledgeSourceProgress,
  KnowledgeSourceRate,
  KnowledgeSourceRateBudget,
  KnowledgeSourceRemoveResult,
  RemovalAsk,
  RemovalReason,
  KnowledgeSourceRotateResult,
  KnowledgeSourceSyncNowResult,
  PathOffer,
  PendingChange,
  RuleOut,
  RulePreview,
  SourceExposure,
  SourceForm,
  StoreCheck,
  SyncProbe,
  UpstreamDisabled,
  WouldDelete,
} from "../lib/knowledgeSources";
import type { ImportArchiveBody, ImportArchiveResult } from "../lib/archiveImport";
import type { RuleInput } from "../lib/sourceRules";
import type { TierCheck } from "../lib/environmentTiers";
import type { RungView, SourceCardSummary } from "./catalog";
import type { LocateAnswer } from "../lib/sourceLocate";
import type { GrantRenewalPreview } from "./grants";
import { sourceAddBody } from "../lib/knowledgeSources";
import { requireApplied } from "../lib/notApplied";
import type { ProfileAnswer, ProfilePreview, SourceProfile } from "../lib/sourceProfile";
import type { SourceDerivation } from "../lib/sourceDerivation";
import type { MiningOptionsChange } from "../lib/decisionMining";

// Namespace-scoped requests; the server authorizes each source-management action.

type Ns = Pick<Identity, "org" | "namespace">;

export interface KnowledgeSourceParsedLink {
  link: string;
  kind: string;
  item: Record<string, unknown>;
  unreadable: string;
}

export interface KnowledgeSourceUpdateChanges {
  /** Sent alone: answer the acknowledgement the source takes now (`exposure`,
   *  `reader_count`, `ack_hash`) and change nothing; beside a github source's
   *  `private_repositories_attested` and its item changes, the one that update takes. */
  dry_run?: boolean;
  /** Sent alone: the `ack_hash` of the caller's own dry run, which renews the source's
   *  acknowledgement at the reader count its collection has now; beside a github source's
   *  `private_repositories_attested` and its item changes, the hash of that update's. */
  collection_wide_ack?: string;
  add_items?: Record<string, unknown>[];
  add_links?: string[];
  remove_items?: Record<string, unknown>[];
  remove_links?: string[];
  include?: string[];
  /** A source shown to every reader of its namespace: turn decision mining on or off. */
  mine_decisions?: boolean;
  /** The same source's mining options: only a field sent changes, and one named in `reset`
   *  goes back to the deployment's default. */
  mining?: MiningOptionsChange;
  /** A slack source adding channels or widening its backfill window: the person posted the
   *  notice in each channel. Without it the server checks the change and answers the notice
   *  and the channels to post it in, writing nothing. */
  members_notified?: boolean;
  /** A slack source: channels to read again from now, once public again or with the app
   *  back in them; needs `members_notified` as an added channel does. */
  read_again?: string[];
  /** A slack source: a new backfill window in days; a wider one needs `members_notified`,
   *  as its notice changes. */
  backfill_days?: number;
  /** A slack source: the followed channels whose notice the person posted, at most
   *  MAX_CONFIRM_CHANNELS, with `members_notified` and nothing else. */
  confirm_channels?: string[];
  /** With `confirm_channels`: the SHA-256 of the notice the person posted; a notice that
   *  changed since is refused `notice_changed`, with the new one. */
  expected_notice_sha256?: string;
  /** A recording source: its whole config, which replaces the stored one. A change that
   *  reads more people or days, or shows them to more readers, than the source's notice
   *  said needs `participants_notified: true` in it; without it the server answers
   *  BAD_CONFIG `notice_required` with the notice in `detail.notice`, writing nothing. */
  config?: Record<string, unknown>;
  /** A recording source: whether citations carry the Zoom share link. Turning them on
   *  needs `confirm`; without it the server answers CONFIRM_REQUIRED with the transcripts
   *  that would carry one. */
  recording_links?: boolean;
  /** A slack source: the emoji name whose reaction on a thread's first message keeps the
   *  thread out; "" clears it. A new name needs `confirm`; without it the server answers
   *  CONFIRM_REQUIRED with the source's `documents`. */
  optout_reaction?: string;
  /** The source's name, confirming a change that exposes or removes content. */
  confirm?: string;
  /** A shared source of a native kind: the options to set; one not sent stays as stored. */
  kind_options?: KnowledgeSourceKindOptions;
  /** A namespace admin's rung for each named data set, a rung as the catalogue card serves
   *  it; null removes a data set's choice. Refused on a rolling source, whose mode is its
   *  `kind_options.rolling_days`. */
  modes?: Record<string, RungView | null>;
  /** A namespace admin's choice of what reads do once the deletion clock is past its
   *  bound: `flag` shows the clock behind, `withhold` leaves the documents out. */
  deletion_lag_action?: "flag" | "withhold";
  /** The card's description; "" clears it. A card field is sent apart from any other
   *  change, beside the other card fields. */
  description?: string;
  /** The card's tags, each prefix:value; [] clears them. */
  tags?: string[];
  /** Item descriptions by item key; "" removes one. */
  item_descriptions?: Record<string, string>;
  /** An item's tags by item key, on a taggable item type only; [] removes them. */
  item_tags?: Record<string, string[]>;
  /** How far readers may rely on the source: primary, authoritative, corroborating or
   *  unrated. */
  authority?: string;
  /** Questions the source answers, each checked by the server; [] clears them. */
  examples?: unknown[];
  /** The card's archive date, YYYY-MM-DD; "" clears it. Sent apart from any other change. */
  archived_on?: string;
  /** The sources that replace it: a name in this place, or namespace/name; [] clears them. */
  preferred_sources?: string[];
  /** A namespace admin's declared upstream rate, sent with no other change (beside
   *  `paused` for a source assigned to a worker); {} clears it. */
  rate_budget?: Partial<KnowledgeSourceRateBudget>;
  /** A namespace admin's secret policy, sent with no other change but
   *  `secret_allow_patterns`: "" follows the deployment default. */
  secret_policy?: SecretPolicy;
  /** RE2 patterns of identifiers that look like credentials and are kept as written;
   *  [] clears them. Sent with no other change but `secret_policy`. */
  secret_allow_patterns?: string[];
  /** A chat source: the authors its copies leave out, member and bot ids and `answer_app`
   *  for posts whose metadata event type is `loom_answer`; [] keeps everyone. Replaces the
   *  stored list. */
  exclude_authors?: string[];
  /** A namespace admin's recheck age in seconds, sent with no other change, on a shared or
   *  connected source whose copies are read per item; 0 turns it off. */
  recheck_after_s?: number;
  /** A namespace admin's own act, sent with no other change but `dry_run` and
   *  `preview_sha256`: every bot enrolled on a source read per item, each with the teams it
   *  answers; it replaces the stored list and [] clears it. */
  audience_admission?: AudienceEnrolmentSent[];
  /** With `audience_admission`: the hash its dry run answered, which a binding the source
   *  does not hold needs. */
  preview_sha256?: string;
  /** A namespace admin's environment tier for the source, "" for the deployment's, and the
   *  override reason that lets one of another tier sync; sent with no other change. */
  tier?: string;
  tier_override_reason?: string;
  /** A namespace admin's unfurl option, whole, sent with no other change: the hosts whose
   *  pages the links of the source's items are quoted from, each limit (null takes the
   *  deployment's) and the key patterns; `{hosts: []}` turns it off. */
  unfurl?: KnowledgeSourceUnfurlChange;
  /** A namespace admin's disclosure setting, sent with no other change: whether a holder
   *  of the declassify role may publish rows drawn from the source's items. */
  disclosure?: SourceDisclosure;
}

export interface KnowledgeSourceUnfurlChange {
  hosts: string[];
  per_item?: number | null;
  timeout_s?: number | null;
  max_chars?: number | null;
  key_patterns?: string[];
}

/** Who may publish rows drawn from a source's items past their lists: a holder of the
 *  collection's declassify role, or nobody. */
export type SourceDisclosure = "declassify_role" | "off";

/** What a source's document writes do with a credential-shaped value; "" follows the
 *  deployment default. */
export type SecretPolicy = "" | "redact" | "hold" | "refuse";

export interface KnowledgeSourceUpdateResult {
  name: string;
  /** A dry run sent alone: what the source exposes, its readers and the hash that renews
   *  its acknowledgement. */
  exposure?: SourceExposure | null;
  reader_count?: number | null;
  ack_hash?: string;
  items: Record<string, unknown>[];
  include: string[];
  config: Record<string, unknown>;
  added: Record<string, unknown>[];
  removed: Record<string, unknown>[];
  probe: KnowledgeSourceProbe;
  /** A slack source: its channels, its backfill window, its read floor and the notice to
   *  post. */
  channels?: KnowledgeSourceChannel[];
  backfill_days?: number | null;
  read_floor_days?: number | null;
  notice?: string;
  /** A slack source whose mining this call turned on while read channels wait for the
   *  notice that names it: the step left; "" or absent otherwise. */
  hint?: string;
  /** A recording source: its recording links as now in force. */
  recording_links?: boolean;
  /** A shared source of a native kind: its options and author-tagged types as stored. */
  kind_options?: KnowledgeSourceKindOptions | null;
  author_tag_types?: string[] | null;
  /** A confirmation: the channels whose reading it started. */
  confirmed?: string[];
  /** A card change: the card as stored, and this call's advice in `card_lint`. */
  card?: Partial<SourceCardSummary> | null;
  /** A tier change: the source's tier check as stored. */
  tier_check?: TierCheck | null;
  /** A github source: the boards (`<owner>/<number>`) this call added to or removed from
   *  its repository items; absent from an older server. */
  boards_added?: string[];
  boards_removed?: string[];
  /** A call that sent `audience_admission`: the list as stored, or with `dry_run` as it
   *  would be stored with what each binding admits; absent otherwise. */
  audience_admission?: AudienceAdmission;
  /** The request fields the server did not know. */
  ignored_args?: string[];
}

/** Resolve link types without accessing the provider or importing content. */
export function parseKnowledgeSourceLinks(
  id: Ns,
  links: string[],
  opts: RequestOpts = {},
): Promise<{ links: KnowledgeSourceParsedLink[] }> {
  return post("/v1/knowledge.source.parse_links", { org: id.org, namespace: id.namespace, links }, opts.signal);
}

export function updateKnowledgeSource(
  id: Ns,
  name: string,
  changes: KnowledgeSourceUpdateChanges,
  opts: RequestOpts = {},
): Promise<KnowledgeSourceUpdateResult> {
  return post("/v1/knowledge.source.update", { ...changes, org: id.org, namespace: id.namespace, name }, opts.signal);
}

interface ProfileUpdateResult {
  preview?: ProfilePreview | null;
  profile?: ProfileAnswer | null;
  ignored_args?: string[] | null;
}

const UPDATE_OP = "knowledge.source.update";

function sendProfile(id: Ns, name: string, profile: Partial<SourceProfile>, dryRun: boolean, opts: RequestOpts) {
  const body = { org: id.org, namespace: id.namespace, name, profile, ...(dryRun ? { dry_run: true } : {}) };
  return post<ProfileUpdateResult>(`/v1/${UPDATE_OP}`, body, opts.signal);
}

/** What a change of the source's link profile would do, with nothing written: `profile`
 *  holds only the keys changed. A server that ignores `profile` or `dry_run` throws
 *  NotAppliedError. A writer may preview; an apply needs a namespace admin. */
export async function previewSourceProfile(
  id: Ns,
  name: string,
  profile: Partial<SourceProfile>,
  opts: RequestOpts = {},
): Promise<ProfilePreview> {
  const answer = requireApplied(UPDATE_OP, await sendProfile(id, name, profile, true, opts), ["profile", "dry_run"]);
  if (!answer.preview) throw new Error("The server answered no preview of the profile change.");
  return answer.preview;
}

/** Apply a change of the source's link profile: a key left out keeps what is stored, and
 *  [] clears a list. */
export async function setSourceProfile(
  id: Ns,
  name: string,
  profile: Partial<SourceProfile>,
  opts: RequestOpts = {},
): Promise<ProfileAnswer> {
  const answer = requireApplied(UPDATE_OP, await sendProfile(id, name, profile, false, opts), ["profile"]);
  if (!answer.profile) throw new Error("The server answered no stored profile.");
  return answer.profile;
}

/** Cancel the running backfill of a source's items, or resume a cancelled one: a namespace
 *  admin's, sent with no other change. The backfill as the server answers it, the change
 *  applied; a server that ignores `derivation` throws NotAppliedError, and one with no
 *  backfill to cancel or resume answers 409. */
export async function setSourceDerivation(
  id: Ns,
  name: string,
  action: "cancel" | "resume",
  opts: RequestOpts = {},
): Promise<SourceDerivation> {
  const body = { org: id.org, namespace: id.namespace, name, derivation: action };
  const sent = await post<{ derivation?: SourceDerivation | null; ignored_args?: string[] | null }>(
    `/v1/${UPDATE_OP}`,
    body,
    opts.signal,
  );
  const answer = requireApplied(UPDATE_OP, sent, ["derivation"]);
  if (!answer.derivation) throw new Error("The server answered no backfill state.");
  return answer.derivation;
}

/** Pause or resume a worker source: `paused` is the one change the request names, since
 *  the server refuses it beside any other change but an assigned source's `rate_budget`. */
export function pauseSource(id: Ns, name: string, paused: boolean): Promise<KnowledgeSourcePauseResult> {
  return post("/v1/knowledge.source.update", { org: id.org, namespace: id.namespace, name, paused });
}

/** `knowledge.source.list`. `unresolved` asks for each source's unresolved-reference
 *  report, which a namespace admin is answered; it is sent only when true, so the body is
 *  otherwise unchanged. */
export async function listKnowledgeSources(
  id: Ns,
  opts: RequestOpts & { unresolved?: boolean } = {},
): Promise<KnowledgeSourceList> {
  return post<KnowledgeSourceList>(
    "/v1/knowledge.source.list",
    { org: id.org, namespace: id.namespace, ...(opts.unresolved ? { unresolved: true } : {}) },
    opts.signal,
  );
}

/** One document source of an org as Health → Sources lists it (`knowledge.source.list_org`). */
export interface OrgSourceRow {
  namespace: string;
  name: string;
  kind: string;
  /** current · behind · not_syncing · paused · unknown, by the rule a read's coverage and the
   *  catalogue card use; a row that shows its `rate` also reads paused while that budget is
   *  paused. A later server may send another. */
  state: string;
  /** When its last sync turn ended; null before the first. */
  last_synced_at: string | null;
  /** The age its copies may reach before it reads as behind; null with none. */
  lag_bound_s: number | null;
  /** The last turn's error as the namespace's readers are shown it; "" for none. */
  detail: string;
  /** Its upstream budget, for an admin of the namespace; null for anyone else, when unread,
   *  and for a connected source. */
  rate: KnowledgeSourceRate | null;
  /** Whether the caller administers the row's namespace. */
  can_retry: boolean;
  /** Its failed items by class; null for a source a worker syncs, a mirrored source, and
   *  before a turn that read its waits; absent from an older server. */
  failed_counts?: FailedCounts | null;
  /** The last turn's status as the source's sync block shows it: ok, failed, rate_limited,
   *  upstream_disabled and the others; "" before any turn; absent from an older server. */
  status?: string;
  /** With `upstream_disabled`: the upstream's reason and what an admin does; null otherwise. */
  disabled?: UpstreamDisabled | null;
  /** The dependency holding the source's sync; null when none holds it. */
  dependency_hold?: DependencyHold | null;
  /** Its last probe, as the source's sync block shows it; null before one and for a source
   *  not shown to every reader of its namespace; absent from an older server. */
  probe?: SyncProbe | null;
  /** Seconds since its last successful pass, or since it was registered when none has
   *  succeeded; null when no time is known; absent from an older server. */
  last_success_age_s?: number | null;
  /** When its first complete listing ended, as `knowledge.source.list` shows the caller in
   *  its `sync`; "" until then and for a source whose sync it is not shown; absent from an
   *  older server. */
  first_full_at?: string;
  /** How far its current listing has come, as `knowledge.source.list` shows it to the
   *  caller; null or absent from a server that does not report it. */
  progress?: KnowledgeSourceProgress | null;
  /** The channel, project, repository or board past the row's bound longest, as the source's
   *  `sync.lagging_container` names it (a Linear project by its id); "" when none is, and
   *  absent from an older server. */
  lagging_container?: string;
}

/** The sources of every page of the caller's scope together, whatever the filters. */
export interface OrgSourceTotals {
  sources: number;
  /** Of those shown to every reader of their namespace, the ones whose last pass failed. */
  failing: number;
}

/** One live registration with a leg in the last 24 hours or a breaker change in the last 7
 *  days, as Health → Sources lists it. */
export interface OrgLiveRow {
  namespace: string;
  name: string;
  engine: string;
  /** closed · open · half_open. */
  breaker: string;
  opened_at: string | null;
  /** Legs over the last 24 hours by outcome, "<state>" or "<state>:<reason>". */
  outcomes_24h: Record<string, number>;
  /** Live legs the org may run at once across the deployment; each process takes a share. */
  org_cap: number;
}

/** A registration of an upstream tenant the org registers more than once, as Health →
 *  Sources → Duplicates lists it (`rows: "duplicates"`). */
export interface OrgDuplicateRow {
  namespace: string;
  name: string;
  kind: string;
  /** The upstream tenant, `<kind>:<tenant id>`. */
  tenant: string;
  /** How its copies are read: `namespace` (collection-wide), `mirrored` or `observed`. */
  access: string;
  /** Why it is kept beside the others; "" when no reason is recorded. */
  duplicate_reason: string;
  /** The other registrations of the tenant in the active namespaces the caller reads, each
   *  with why it is kept ("" for no reason recorded). One in a namespace the caller does not
   *  read is neither named nor counted. */
  others: { namespace: string; name: string; duplicate_reason: string }[];
}

export interface OrgSourcePage {
  sources: OrgSourceRow[];
  live: OrgLiveRow[];
  /** `rows: "duplicates"` alone; absent from an older server. */
  duplicates?: OrgDuplicateRow[];
  /** The call that reads the next page, with the filters and the next cursor; null on the
   *  last. */
  next: { op: string; arguments: OrgSourcesRequest } | null;
  /** `<op>: <effect> (<reason>)` notes of what the answer left unread. */
  degraded?: string[];
  /** On the first page of synced rows; null on any other, absent from an older server. */
  totals?: OrgSourceTotals | null;
  /** The request's fields the server did not read: an older server names `states`. */
  ignored_args?: string[];
  /** Sync turns run at once on each pod that runs sync turns; null or absent when the
   *  server does not report it. */
  sync_concurrency?: number | null;
}

/** A `knowledge.source.list_org` request. `states` and `kinds` filter the synced rows, so
 *  a page may hold fewer rows than `page_size`, or none, and still carry `next`. */
export interface OrgSourcesRequest {
  org: string;
  rows: "synced" | "live" | "duplicates";
  page_size: number;
  cursor?: string;
  states?: string[];
  kinds?: string[];
}

/** A page of the org's document sources (`rows: "synced"`) or live registrations
 *  (`rows: "live"`), for an org admin; the next page's request is the last page's
 *  `next.arguments`. */
export function listOrgSources(body: OrgSourcesRequest, opts: RequestOpts = {}): Promise<OrgSourcePage> {
  return post<OrgSourcePage>("/v1/knowledge.source.list_org", body, opts.signal);
}

/** A registration a consolidation names. */
export interface SourceAt {
  namespace: string;
  name: string;
}

/** A `knowledge.source.consolidate` request: a dry run unless `dry_run` is false, which
 *  sends the dry run's `preview_sha256`. */
export interface ConsolidateRequest {
  org: string;
  survivor: SourceAt;
  retiring: SourceAt[];
  dry_run: boolean;
  preview_sha256?: string;
  extend?: boolean;
  keep_reason?: string;
}

/** A grant that keeps readers of a retiring copy reading, on the survivor's namespace. */
export interface ConsolidateOffer {
  namespace: string;
  subject: string;
  role: "viewer";
  /** The people named in `losing_reach` it keeps reading. */
  keeps: number;
  /** `items` is null where your labels may hide a copy in the source's namespace. */
  opens: { namespace: string; name: string; items: number | null }[];
  opens_truncated: boolean;
  renewal: GrantRenewalPreview;
}

/** One retiring registration in a consolidation's answer. Its counts are null when the
 *  answer's `counts_withheld` is true. */
export interface ConsolidateRetiring {
  namespace: string;
  name: string;
  items: number | null;
  shared: number | null;
  only_here: number | null;
  only_here_named: string[];
  only_here_named_truncated: boolean | null;
  labelled_rows: number | null;
  labelled_rows_truncated: boolean | null;
  decisions: number;
  decisions_kept: number;
  extendable: boolean;
  /** Null when the counts are withheld and `extend` or `keep_reason` leaves it to them. */
  outcome: "retire" | "extend" | "keep" | null;
  done: boolean;
}

export interface ConsolidateAnswer {
  org: string;
  survivor: SourceAt;
  dry_run: boolean;
  retiring: ConsolidateRetiring[];
  /** A dry run: who loses reach, named where you may list a grant that admits them;
   *  `everyone` and `public` stand for those grants. */
  losing_reach: string[];
  losing_reach_truncated: boolean;
  /** A dry run: how many people lose reach, named or not. */
  losing_reach_count: number;
  offers: ConsolidateOffer[];
  /** '' when `counts_withheld`, whose confirm is refused, except under `read_per_item`
   *  with neither `extend` nor `keep_reason` sent: that confirm retires every registration
   *  named without counting, unless a registration read per item retires into a survivor
   *  read collection-wide. */
  preview_sha256: string;
  /** A registration the consolidation counts is read per item (`read_per_item`), your
   *  labels may hide a copy in a namespace it counts, or Loom could not judge them: no
   *  count is answered, no admin confirms while Loom cannot judge the labels, and where
   *  the labels decide only an admin whose labels hide no copy there confirms it. */
  counts_withheld: boolean;
  /** The counts are withheld because a registration is read per item: with a hash the
   *  confirm retires the registrations without counts, and without one they are finished
   *  by hand. Absent from an older server. */
  read_per_item?: boolean;
  /** `<provider>: <effect>` notes of what the answer left out: a dry run that could not
   *  check a namespace for the caller lists none of its sources under an offer and notes
   *  `identity: source_opens_unverified`; one whose counts are withheld because your labels
   *  could not be read notes `knowledge.source.consolidate: label_scope_unread`, and
   *  because the org holds more removal entries than the server reads
   *  `knowledge.source.consolidate: label_removals_past_bound`; an offer whose sources'
   *  item counts went unjudged because your labels could not be read notes
   *  `knowledge.source.consolidate: opens_label_scope_unread`. */
  degraded?: string[];
}

/** Consolidate registrations of one upstream into `survivor`: an org admin's act, a dry run
 *  first, then its confirm with the dry run's hash. */
export function consolidateSources(body: ConsolidateRequest, opts: RequestOpts = {}): Promise<ConsolidateAnswer> {
  return post<ConsolidateAnswer>("/v1/knowledge.source.consolidate", body, opts.signal);
}

export async function inspectKnowledgeSource(
  id: Ns,
  name: string,
  opts: RequestOpts = {},
): Promise<KnowledgeSourceDetail> {
  return post("/v1/knowledge.source.inspect", { org: id.org, namespace: id.namespace, name }, opts.signal);
}

/** Whether a person reads an item, and why, as reason codes only: the answer holds no title,
 *  text or count. */
export interface AccessExplanation {
  reads: boolean;
  codes: string[];
  ignored_args?: string[] | null;
}

/** Why `principal` (an email or a sign-in subject) can or cannot read `item` (its address as
 *  its source names it) in the place. */
export async function explainAccess(
  id: Ns,
  item: string,
  principal: string,
  opts: RequestOpts & { audience?: string } = {},
): Promise<AccessExplanation> {
  // A group audience is sent only when one was typed: the principal is then a bot.
  const audience = opts.audience ? { audience: opts.audience } : {};
  return post<AccessExplanation>(
    "/v1/knowledge.access.explain",
    { org: id.org, namespace: id.namespace, item, principal, ...audience },
    opts.signal,
  );
}

/** Where Loom stands on `entries`, links or stored addresses, across the place's sources:
 *  read from stored state, with no upstream call. Closing the dialog aborts the call
 *  through `opts.signal`. */
export async function locateLinks(id: Ns, entries: string[], opts: RequestOpts = {}): Promise<LocateAnswer> {
  return post<LocateAnswer>(
    "/v1/knowledge.source.locate",
    { org: id.org, namespace: id.namespace, entries },
    opts.signal,
  );
}

/** `dryRun` probes the credential and stores nothing. */
/** `collectionWideAck`: the check's `ack_hash`, sent with an add whose Who reads pick needs
 *  the acknowledgement; a check never sends one. */
export async function addKnowledgeSource(
  id: Ns,
  form: SourceForm,
  dryRun: boolean,
  collectionWideAck?: string,
): Promise<KnowledgeSourceAddResult> {
  const body = sourceAddBody(id.org, id.namespace, form, dryRun);
  return post<KnowledgeSourceAddResult>(
    "/v1/knowledge.source.add",
    collectionWideAck ? { ...body, collection_wide_ack: collectionWideAck } : body,
  );
}

/** Closing the Check dialog aborts the probe through `opts.signal`. */
export async function checkKnowledgeSource(
  id: Ns,
  name: string,
  opts: RequestOpts = {},
): Promise<KnowledgeSourceCheckResult> {
  return post<KnowledgeSourceCheckResult>(
    "/v1/knowledge.source.check",
    { org: id.org, namespace: id.namespace, name },
    opts.signal,
  );
}

export async function rotateKnowledgeSource(
  id: Ns,
  name: string,
  credential: string,
): Promise<KnowledgeSourceRotateResult> {
  return post<KnowledgeSourceRotateResult>("/v1/knowledge.source.rotate", {
    org: id.org,
    namespace: id.namespace,
    name,
    credential,
  });
}

/** Retires a source. `forGood`: its documents are removed for good too, which cannot be
 *  undone, recorded with why and who asked (an empty requester records the caller). */
export async function removeKnowledgeSource(
  id: Ns,
  name: string,
  confirm: string,
  forGood: RemovalAsk | null = null,
): Promise<KnowledgeSourceRemoveResult> {
  return post<KnowledgeSourceRemoveResult>("/v1/knowledge.source.remove", {
    org: id.org,
    namespace: id.namespace,
    name,
    confirm,
    ...(forGood ? { delete_documents: true, ...askedBody(forGood) } : {}),
  });
}

/** Records a sync request. `acceptAbsent`: the request also accepts the loss of the copies
 *  an assigned source's held retirement keeps, which takes a turn that lists every
 *  document, so `full` is sent true whatever it says. A server a release behind names
 *  `accept_absent` in the answer's `ignored_args` and records a plain full request.
 *  `retry`: the failure classes whose given-up items get one more try, sent without
 *  `full`, which the server refuses beside it. */
export async function syncKnowledgeSourceNow(
  id: Ns,
  name: string,
  full: boolean,
  acceptAbsent = false,
  retry?: FailureClass[],
): Promise<KnowledgeSourceSyncNowResult> {
  return post<KnowledgeSourceSyncNowResult>("/v1/knowledge.source.sync_now", {
    org: id.org,
    namespace: id.namespace,
    name,
    ...(retry?.length ? { retry } : acceptAbsent ? { full: true, accept_absent: true } : { full }),
  });
}

/** Ask the worker of a source assigned to a worker subject to qualify the source's spec at
 *  its next claim, or, with `profileDigest`, the revision of that digest mounted beside it.
 *  `qualify` runs alone; `profile_digest` is sent only for a revision. */
export function requestQualification(id: Ns, name: string, profileDigest = ""): Promise<KnowledgeSourceSyncNowResult> {
  return post<KnowledgeSourceSyncNowResult>("/v1/knowledge.source.sync_now", {
    org: id.org,
    namespace: id.namespace,
    name,
    qualify: true,
    ...(profileDigest ? { profile_digest: profileDigest } : {}),
  });
}

/** A partial update of a source's retention. A change that deletes stored documents sends
 *  a dry run first, then `confirm` (the source's name) with the dry run's
 *  `preview_sha256`; `cancel_pending` alone stops a pending change. */
export interface SetRetentionBody {
  retention_days?: number;
  retention_scope?: "discussions" | "all";
  /** A recording source: delete copies of transcripts Zoom deleted; on needs a done check. */
  follow_store?: boolean;
  /** A recording source: start a Zoom check, or answer the one running; sent alone. */
  start_store_check?: boolean;
  /** A source assigned to a worker: how many days before it was added its first run reads;
   *  0 reads nothing from before. It deletes nothing stored. */
  backfill_days?: number;
  /** A source assigned to a worker: its first run reads every item; not with
   *  `backfill_days`. */
  backfill_all?: boolean;
  cancel_pending?: string;
  dry_run?: boolean;
  confirm?: string;
  preview_sha256?: string;
}

export interface SetRetentionResult {
  name: string;
  retention_days: number;
  retention_scope: string;
  effective_retention: EffectiveRetention | null;
  changed: boolean;
  would_delete: WouldDelete | null;
  pending_change: PendingChange | null;
  previous: {
    retention_days: number;
    retention_scope: string;
    follow_store?: boolean;
    backfill_days?: number | null;
  } | null;
  /** A source assigned to a worker: its first-run window after the call; null when it
   *  reads every item and on any other source, absent from an older server. */
  backfill_days?: number | null;
  /** What a cancel kept, as a sentence. */
  restored: string;
  retention_unreadable: boolean;
  /** Absent from an older server. */
  follow_store?: boolean;
  store_check?: StoreCheck | null;
  ignored_args?: string[];
}

/** Sets, previews or cancels a source's retention (namespace admins). Not idempotent: a
 *  failed confirm may have opened its pending change. */
export function setSourceRetention(id: Ns, name: string, body: SetRetentionBody): Promise<SetRetentionResult> {
  return post("/v1/knowledge.source.set_retention", { ...body, org: id.org, namespace: id.namespace, name });
}

/** Stops a chat source's archive import job, or counts what an undo of an ended one
 *  removes and then starts that undo (namespace admins). Not idempotent: a failed undo
 *  confirm may have queued the undo. The import's own preview and confirm are the command
 *  line's, which uploaded the export. */
export function importArchive(id: Ns, name: string, body: ImportArchiveBody): Promise<ImportArchiveResult> {
  return post("/v1/knowledge.source.import_archive", { ...body, org: id.org, namespace: id.namespace, name });
}

/** A change of a source's exclusion rules. A rule that deletes stored items, and any
 *  removal, sends a dry run first, then `confirm` (the source's name), with the dry run's
 *  `preview_sha256` for a rule that deletes; `cancel_pending` alone stops a rule's pending
 *  change, removing the rule. */
export interface SetRulesBody {
  add?: RuleInput[];
  remove?: string[];
  cancel_pending?: string;
  dry_run?: boolean;
  confirm?: string;
  preview_sha256?: string;
}

export interface SetRulesResult {
  name: string;
  /** The source's active rules after the call. */
  rules: RuleOut[];
  /** One per added rule, then one per removed rule. */
  previews: RulePreview[];
  /** A dry run's counts when an added rule deletes stored items; null otherwise. */
  would_delete: WouldDelete | null;
  /** Items a removed rule excluded that the store still lists, read again at the next sync;
   *  null when the caller's labels may hide a document of the namespace. */
  returns_now: number | null;
  returns_now_exact: boolean;
  pending_changes: PendingChange[];
  /** What a removal or a cancel did, as a sentence. */
  removed: string;
  changed: boolean;
  ignored_args?: string[];
}

/** Adds, previews, removes or cancels a source's exclusion rules (namespace admins). Not
 *  idempotent: a failed confirm may have written its rule. */
export function setSourceRules(id: Ns, name: string, body: SetRulesBody): Promise<SetRulesResult> {
  return post("/v1/knowledge.source.set_rules", { ...body, org: id.org, namespace: id.namespace, name });
}

/** Lists a source's held values (`cursor`: the last answer's `next_cursor`), or
 *  releases or purges the one `item_id` names; `confirm` is the item id again, without
 *  which the server describes the item and changes nothing. Not idempotent. */
export function knowledgeSourceHeld(
  id: Ns,
  name: string,
  body: { action?: "list" | "release" | "purge"; item_id?: string; confirm?: string; cursor?: string },
  opts: RequestOpts = {},
): Promise<HeldAnswer> {
  return post<HeldAnswer>(
    "/v1/knowledge.source.held",
    { ...body, org: id.org, namespace: id.namespace, name },
    opts.signal,
  );
}

/** Changes a source's exclusion list: `add` excludes the documents at these addresses,
 *  retiring their copies, and `remove` lets excluded documents back in. Each address is a
 *  document's `source_uri`. Not idempotent: a failed call may have written the list. */
/** `asked`: why the documents are excluded and who asked, recorded in the audit log; an
 *  older server names them in `ignored_args`. */
export function excludeFromSource(
  id: Ns,
  name: string,
  change: { add?: string[]; remove?: string[] },
  asked: RemovalAsk | null = null,
): Promise<KnowledgeSourceExcludeResult> {
  return post<KnowledgeSourceExcludeResult>("/v1/knowledge.source.exclude", {
    org: id.org,
    namespace: id.namespace,
    name,
    add: change.add ?? [],
    remove: change.remove ?? [],
    ...(asked ? askedBody(asked) : {}),
  });
}

/** A worker source as its preview and its registration take it. `replaces`: the id of the
 *  caller's own source of this name whose selection the request replaces; every other
 *  field but `selection` is then that source's own. */
export interface WorkerSourceSetupBody {
  name: string;
  worker_id: string;
  profile_digest: string;
  connection_id: string;
  mode: "live" | "snapshot" | "selected_refresh";
  /** Seconds between refreshes of a `selected_refresh` source; null for another mode. */
  interval_seconds: number | null;
  team_access: boolean;
  /** The exact resources the source reads, in order. */
  selection: { type: "resource"; id: string }[];
  /** Left out by a first registration. */
  replaces?: string;
}

/** What a preview answers: with `ok`, what the source reads and keeps, the proof a
 *  registration sends back (`fingerprint`, `evidence`, usable until `expires_at`, Unix
 *  seconds) and what a replacement changes. Any other status carries nothing else. */
export interface WorkerSourcePreview {
  status: string;
  reader_policy?: string | null;
  stores_copy?: boolean | null;
  disclosure?: string | null;
  selected?: number | null;
  fingerprint?: string | null;
  evidence?: string | null;
  expires_at?: number | null;
  /** Resources the new selection adds, drops and shares with the held one. */
  adds?: number | null;
  removes?: number | null;
  keeps?: number | null;
  /** Whether each member who linked the source must link it again. */
  team_links_end?: boolean | null;
  /** Stored copies the new selection does not hold, which the next turn removes. */
  retiring?: number | null;
}

export interface WorkerSourceRegistered {
  status: string;
  source_id?: string | null;
  name?: string | null;
  /** What a replacement does to the stored copies: `retiring`, `kept` or `none`. */
  copies?: string | null;
  retiring?: number | null;
}

/** Check a worker source's selection through the caller's own account; nothing is
 *  written. The server proves access to each resource inside the call, which outlasts the
 *  default bound for a large selection, so the call takes the long one, and the caller's
 *  signal still cancels it. */
export function previewWorkerSource(
  id: Ns,
  setup: WorkerSourceSetupBody,
  opts: RequestOpts = {},
): Promise<WorkerSourcePreview> {
  return post(
    "/v1/knowledge.source.worker_preview",
    { org: id.org, namespace: id.namespace, ...setup },
    longSignal(opts.signal),
  );
}

/** Register the worker source a preview showed, with that preview's proof. */
export function registerWorkerSource(
  id: Ns,
  setup: WorkerSourceSetupBody,
  fingerprint: string,
  evidence: string,
): Promise<WorkerSourceRegistered> {
  return post("/v1/knowledge.source.worker_register", {
    org: id.org,
    namespace: id.namespace,
    ...setup,
    fingerprint,
    evidence,
  });
}

/** A source's assignment to a worker subject, as the assignment and its preview take it:
 *  the whole assignment is sent each time, and the server changes the stored one to it. */
export interface SourceAssignment {
  name: string;
  worker_subject: string;
  reader: string;
  ref: string;
  generation: number;
  profile_digest: string;
  /** `selected`: the items are the documents; `listed`: the one item is a container. */
  selection: string;
  changed_since: boolean;
  items: { id: string }[];
  max_documents: number;
  paused: boolean;
  /** Who reads the copies: `namespace`, every reader of the namespace; `mirrored`, the
   *  readers each upload's access list names. Left out, a held source keeps its own;
   *  another switches it, and a switch to `namespace` needs `preview_sha256`. */
  access?: "namespace" | "mirrored";
  /** With `mirrored`: seconds a copy's list is trusted after the worker read it; left
   *  out, the deployment's default. */
  permission_lag_bound_s?: number;
  /** The `preview_sha256` of this assignment's preview: confirms a switch to
   *  `namespace`, which widens who reads the copies. */
  preview_sha256?: string;
  /** Of a `table` or `push` source: the webhook_id of a namespace webhook that takes
   *  `source.erasure_notice`, told when an erasure removes the source's documents; ""
   *  clears it. Left out, the source keeps its own. */
  owner_webhook?: string;
  /** Of a `table` or `push` source: its documents are produced from Loom reads, so each
   *  declares what it came from. Left out, the source keeps its own. */
  derived?: boolean;
  /** `email_thread`: a mail source, which reads the mailboxes `mailboxes` names. */
  shape?: "email_thread";
  /** A mail source's mailboxes or list archives, each an email address. */
  mailboxes?: string[];
  /** A person admin's attestation of a mailbox's purpose and owning team, by address, or
   *  `{address, withdraw: true}`; addresses not sent keep theirs. */
  mailbox_attestations?: MailboxAttestation[];
  /** A person admin's acknowledgement that the credential's reach cannot be checked. */
  mailbox_credential_ack?: boolean;
  /** Of a source every reader of the namespace reads: whether its provider restricts items
   *  per person (`per_item`) or not (`none`). Left out, a held source keeps its own; a
   *  person's assignment that makes or widens such a source without one is refused. */
  upstream_rights?: "per_item" | "none";
  /** The review's `ack_hash`: acknowledges what the source exposes to every reader of the
   *  namespace and how many read it. A review never sends one. */
  collection_wide_ack?: string;
  /** A mail source's senders outside the organization: `include`, `omit_bodies` (each
   *  turn without its body) or `exclude`. Left out, the source keeps its own. */
  external_senders?: ExternalSenders;
  /** Addresses or `@domain`s whose messages a mail source leaves out; replaces the list. */
  sender_exclusions?: string[];
  /** Whether a mail source keeps automated mail; left out, the source keeps its own. */
  automated_senders?: "include" | "exclude";
  /** Whether each message's turn lists its attachments' names and sizes. */
  attachment_names?: "on" | "off";
}

export type ExternalSenders = "include" | "omit_bodies" | "exclude";

/** A mail source's terms as the server words them: `mail_terms_line`, the line its card
 *  shows, and `external_senders_effective`, the rule its outside senders are kept under.
 *  Absent for any other source and from an older server. */
export interface MailTerms {
  mail_terms_line?: string;
  external_senders_effective?: ExternalSenders;
}

export type MailboxAttestation =
  | { address: string; purpose: string; owner: string }
  | { address: string; withdraw: true };

/** One mailbox of a mail source with the personal-mailbox guard's verdict. The texts are
 *  the server's: `text` the card's line, `scope_text` a second line, `refusal` a refused
 *  mailbox's full refusal; never a person's name or address. */
export interface MailboxVerdict {
  address: string;
  verdict: "ok" | "pending" | "refused";
  rule: string;
  text: string;
  scope_text: string;
  refusal: string;
  credential_scope_verified: boolean;
  purpose: string;
  owner: string;
}

/** A kept decision a narrowing splits that has a version that moves or is stated again:
 *  its versions that move to decisions only each document's readers see, those that
 *  stay, and those of them re-derived from the collection's other sources. */
export interface AffectedDecision {
  memory_key: string;
  /** "" for a sensitive decision, and for one whose row the caller does not read. */
  scenario: string;
  moving: string[];
  staying: string[];
  rederive: string[];
}

/** The decisions mined from a source's copies that a switch of its access concerns: those
 *  people confirmed, pinned or edited (`move`) and the unreviewed ones (`retire`). */
export interface DecisionSwitchPreview {
  move: number;
  retire: number;
  /** With a narrowing: the kept decisions with a version that moves or is stated again,
   *  at most 100, and how many there are. Absent from an older server. */
  affected?: AffectedDecision[];
  affected_total?: number;
}

/** What an assignment would do: whether it makes or changes the source, who reads the
 *  copies, whether a copy is stored, whether later matches are included and how many
 *  items it names. A mirrored plan also answers the deployment's limits on its bound,
 *  0 otherwise and from a server that does not send them. */
export interface AssignmentPreview extends MailTerms {
  name: string;
  source_id: string;
  created: boolean;
  changed: boolean;
  access_rule: AccessRule;
  stores_copy: boolean;
  includes_later_matches: boolean;
  item_count: number;
  permission_lag_bound_min_s?: number;
  permission_lag_bound_max_s?: number;
  permission_lag_bound_default_s?: number;
  /** A switch of a held source's access: `narrow` (namespace to mirrored) or `widen`
   *  (mirrored to namespace), "" for none; then the copies the source holds now, of a
   *  mirrored source's those whose list is past its bound, and the people who read them
   *  through grants on the namespace and the collections above it. A widening answers the
   *  `preview_sha256` that confirms it; a narrowing the grant subjects you can see who
   *  lose reach and the decisions it keeps. Absent from an older server. */
  switch?: "" | "narrow" | "widen";
  copies?: number;
  access_stale?: number;
  readers?: number;
  preview_sha256?: string;
  losing_reach?: string[];
  /** More lose reach than `losing_reach` lists. */
  losing_reach_truncated?: boolean;
  /** With a switch: the decisions mined from the copies that people confirmed, pinned or
   *  edited (`move`), which a widening moves and a narrowing keeps, and the unreviewed ones
   *  (`retire`), which a widening mines again; outside the hash. Absent or null from an
   *  older server. */
  decisions?: DecisionSwitchPreview | null;
  /** Of a call that sends a mail field: each mailbox with the verdict decided now, as the
   *  assignment would answer it. Absent from a server a release behind, which names the
   *  mail fields in `ignored_args`. */
  mailboxes?: MailboxVerdict[];
  /** The Who reads offers and, when one needs the acknowledgement, what the source exposes,
   *  its readers and the hash the save sends as `collection_wide_ack`. Absent from an
   *  older server. */
  paths?: PathOffer[];
  exposure?: SourceExposure | null;
  reader_count?: number | null;
  ack_hash?: string;
  ignored_args?: string[];
}

export interface AssignmentSaved extends MailTerms {
  name: string;
  source_id: string;
  created: boolean;
  changed: boolean;
  /** Of a call that sends a mail field: each mailbox with the verdict decided now. Absent
   *  from a server a release behind, which names the mail fields in `ignored_args`. */
  mailboxes?: MailboxVerdict[];
  ignored_args?: string[];
  /** How the call switched who reads the copies; "" for no switch. */
  switch?: "" | "narrow" | "widen";
}

/** Preview an assignment with the assignment's own checks; nothing is written. */
export function previewAssignment(
  id: Ns,
  assignment: SourceAssignment,
  opts: RequestOpts = {},
): Promise<AssignmentPreview> {
  return post(
    "/v1/knowledge.source.worker_assign_preview",
    { org: id.org, namespace: id.namespace, ...assignment },
    opts.signal,
  );
}

/** Whether a source may be assigned as mirrored: `off`, `pending` or `enforced`. Only at
 *  `enforced` is a source assigned as mirrored. */
export type AccessLists = "off" | "pending" | "enforced";

/** The deployment's `AccessLists`, from `ops.capabilities`: `off` while it has mirrored
 *  sources off (`mirrored_sources: false`), `enforced` once every live process stores and
 *  checks a mirrored source's access lists (`access_lists`), `pending` before. */
export async function accessListsState(signal?: AbortSignal): Promise<AccessLists> {
  const out = await post<{ access_lists?: string; mirrored_sources?: boolean | null }>(
    "/v1/ops.capabilities",
    {},
    signal,
  );
  if (out.mirrored_sources === false) return "off";
  return out.access_lists === "enforced" ? "enforced" : "pending";
}

/** Send a source's whole assignment; only the subject that assigned it is answered. */
export function assignSource(id: Ns, assignment: SourceAssignment): Promise<AssignmentSaved> {
  return post("/v1/knowledge.source.worker_assign", { org: id.org, namespace: id.namespace, ...assignment });
}

/** Position in a collection's ordered worker profile list: an answer's `next_page`. */
export interface WorkerProfileCursor {
  worker_id: string;
  profile_digest: string;
}

/** One approved worker profile with the caller's own account on it: ids only. */
export interface WorkerAccountChoice {
  worker_id: string;
  profile_digest: string;
  approved_modes: string[];
  approved_team_access: boolean;
  /** Who creates an account on the profile; a server that does not say reads as `operator`. */
  authorization?: "person" | "operator";
  /** Whether the profile's worker enrolls accounts; absent from a server that does not say. */
  enrollment_configured?: boolean;
  account_linked: boolean;
  connection_id?: string | null;
  /** Exact decimal text; "0" when the caller has no account. */
  connection_generation: string;
}

export interface WorkerAccountsPage {
  status: "ok" | "denied" | "unavailable";
  profiles?: WorkerAccountChoice[];
  next_page?: WorkerProfileCursor | null;
}

export interface WorkerDisconnectResult {
  status: "ok" | "denied" | "overloaded" | "unavailable";
  credential?: "deleted" | "kept" | "pending" | "none";
}

/** The worker profiles a collection approves, with the caller's own account on each. */
export function listWorkerAccounts(
  org: string,
  namespace: string,
  page: { limit: number; after?: WorkerProfileCursor | null },
  opts: RequestOpts = {},
): Promise<WorkerAccountsPage> {
  const body = { org, namespace, limit: page.limit, ...(page.after ? { after: page.after } : {}) };
  return post("/v1/knowledge.source.worker_accounts", body, opts.signal);
}

/** Disconnect the caller's own accounts on one profile of a collection. */
export function disconnectWorkerAccount(
  org: string,
  namespace: string,
  workerId: string,
  profileDigest: string,
  opts: RequestOpts = {},
): Promise<WorkerDisconnectResult> {
  return post(
    "/v1/knowledge.source.worker_disconnect",
    { org, namespace, worker_id: workerId, profile_digest: profileDigest },
    opts.signal,
  );
}

export interface WorkerEnrollResult {
  status: "ok" | "denied" | "overloaded" | "timeout" | "unavailable";
}

/** Enroll the connection an operator provisions for the caller on one approved profile.
 *  The generation is the typed decimal text: a number would round one above 2^53. Like
 *  the link and the unlink below, the call takes no abort signal, since the server may
 *  have applied a write whose answer the caller stopped waiting for, and no idempotency
 *  key. */
export function enrollWorkerAccount(
  org: string,
  namespace: string,
  account: { workerId: string; profileDigest: string; connectionId: string; connectionGeneration: string },
): Promise<WorkerEnrollResult> {
  return post("/v1/knowledge.source.worker_enroll", {
    org,
    namespace,
    worker_id: account.workerId,
    profile_digest: account.profileDigest,
    connection_id: account.connectionId,
    connection_generation: account.connectionGeneration,
  });
}

export interface WorkerLinkResult {
  status: "ok" | "denied" | "overloaded" | "unavailable";
}

/** Read the team source `name` through the caller's own account `connectionId`. */
export function linkWorkerSource(
  org: string,
  namespace: string,
  name: string,
  connectionId: string,
): Promise<WorkerLinkResult> {
  return post("/v1/knowledge.source.worker_link", { org, namespace, name, connection_id: connectionId });
}

/** End the caller's own link to the worker source `name`, or, with `reader`, the links of
 *  that reader, which the server takes from a collection administrator. `ok` says none of
 *  them is active, whether or not this call ended one. A reader that is given is sent as
 *  it is, an empty one included, which the server refuses: only a call that passes no
 *  reader is the caller's own unlink. */
export function unlinkWorkerSource(
  org: string,
  namespace: string,
  name: string,
  reader?: string,
): Promise<WorkerLinkResult> {
  return post("/v1/knowledge.source.worker_unlink", {
    org,
    namespace,
    name,
    ...(reader === undefined ? {} : { reader }),
  });
}

/** One worker profile the operator provisions for the organization, or a stored approval
 *  of one the operator removed, with what the collection approves on it: ids only. */
export interface WorkerProfileChoice {
  worker_id: string;
  profile_digest: string;
  /** The modes the operator allows; none for an approval of a removed profile. */
  provisioned_modes: string[];
  approved_modes: string[];
  provisioned_team_access: boolean;
  approved_team_access: boolean;
  enrollment_configured: boolean;
  /** A stored approval is active, even where the operator allows none of its modes now. */
  approval_active: boolean;
  /** Exact decimal text, sent back as it was read; "0" when the collection has none. */
  approval_generation: string;
  /** What the operator states the profile lets leave the worker: null when it states
   *  nothing, absent from a server that sends no statement. */
  fields?: { keep: string[]; redact: string[] } | null;
  /** What the profile's spec is proven to do, from the newest qualification report of its
   *  digest on a source of this collection: null when no source here holds one, absent
   *  from a server that sends none. */
  spec?: WorkerSpecSummary | null;
}

/** A worker profile's spec as its newest report proves it: the highest ceiling of its data
 *  sets, and each data set's declared words and ceiling. */
export interface WorkerSpecSummary {
  /** The upstream API version the spec's mapping was reviewed against; "" for none. */
  api_version: string;
  /** `http` or `mcp`; a later server may send another. */
  transport: string;
  ceiling: string;
  data_sets: { name: string; declared_words: string[]; ceiling: string }[];
  qualified_at?: string | null;
}

export interface WorkerProfilesPage {
  status: "ok" | "denied" | "unavailable";
  profiles?: WorkerProfileChoice[];
  next_page?: WorkerProfileCursor | null;
}

export interface WorkerApprovalResult {
  status: "ok" | "denied" | "stale" | "unavailable";
  /** The approval's generation after the change, when `status` is `ok`. */
  approval_generation?: string | null;
}

/** The worker profiles the operator provisions for the organization, with what the
 *  collection approves on each; the server answers a collection administrator. */
export function listWorkerProfiles(
  org: string,
  namespace: string,
  page: { limit: number; after?: WorkerProfileCursor | null },
  opts: RequestOpts = {},
): Promise<WorkerProfilesPage> {
  const body = { org, namespace, limit: page.limit, ...(page.after ? { after: page.after } : {}) };
  return post("/v1/knowledge.source.worker_profiles", body, opts.signal);
}

/** Set what a collection approves on one profile; no mode revokes the approval. The call
 *  takes no abort signal, since the server may have applied a change whose answer the
 *  caller stopped waiting for, and no idempotency key: it applies only to
 *  `expectedGeneration`, the text the list answered, so a repeat answers `stale`. */
export function approveWorkerProfile(
  org: string,
  namespace: string,
  approval: {
    workerId: string;
    profileDigest: string;
    modes: string[];
    teamAccess: boolean;
    expectedGeneration: string;
  },
): Promise<WorkerApprovalResult> {
  return post("/v1/knowledge.source.worker_approve", {
    org,
    namespace,
    worker_id: approval.workerId,
    profile_digest: approval.profileDigest,
    modes: approval.modes,
    team_access: approval.teamAccess,
    expected_generation: approval.expectedGeneration,
  });
}

/** What the server behind a worker account supports. With `ok`, a word for each key:
 *  `supported`, `unsupported` or `unknown`; any other status carries none. */
export type WorkerCapabilities = { status: string } & Partial<Record<CapabilityKey, string | null>>;

/** One worker account: its worker, its profile and the caller's own connection on it. */
export interface WorkerAccountIds {
  workerId: string;
  profileDigest: string;
  connectionId: string;
}

/** Ask the worker what the server behind the caller's own account supports. The answer is
 *  returned as sent and kept nowhere: each call asks the worker again. */
export function workerCapabilities(
  org: string,
  namespace: string,
  account: WorkerAccountIds,
  opts: RequestOpts = {},
): Promise<WorkerCapabilities> {
  return post(
    "/v1/knowledge.source.worker_capabilities",
    {
      org,
      namespace,
      worker_id: account.workerId,
      profile_digest: account.profileDigest,
      connection_id: account.connectionId,
    },
    opts.signal,
  );
}

/** One resource of a worker account: the exact id a selection names, and the server's
 *  title for it. */
export interface WorkerResource {
  id: string;
  title: string;
}

export type WorkerResourcesStatus =
  | "ok"
  | "denied"
  | "reconnect"
  | "unsupported"
  | "overloaded"
  | "timeout"
  | "unavailable";

/** One page of an account's resources. `next_cursor` reads the page after it, with the
 *  same query. `complete` says this page is the last the server offers and holds every row
 *  of it; without it the pages read may not be everything. Only `ok` carries rows. */
export interface WorkerResourcesPage {
  status: WorkerResourcesStatus;
  items: WorkerResource[];
  next_cursor?: string | null;
  complete?: boolean;
}

/** List the resources of the caller's own worker account, or search them with `query`.
 *  The answer is returned as sent and kept nowhere: each call asks the worker again. */
export function listWorkerResources(
  id: Ns,
  account: WorkerAccountIds,
  opts: { query?: string; cursor?: string | null; signal?: AbortSignal } = {},
): Promise<WorkerResourcesPage> {
  return post(
    "/v1/knowledge.source.worker_resources",
    {
      org: id.org,
      namespace: id.namespace,
      worker_id: account.workerId,
      profile_digest: account.profileDigest,
      connection_id: account.connectionId,
      query: opts.query ?? "",
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
    },
    opts.signal,
  );
}

/** A removal's reason, and its requester only when one was typed. */
function askedBody(asked: RemovalAsk): { reason: RemovalReason; requester?: string } {
  const requester = asked.requester.trim();
  return requester ? { reason: asked.reason, requester } : { reason: asked.reason };
}
