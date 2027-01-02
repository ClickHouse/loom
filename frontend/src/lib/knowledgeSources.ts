/**
 * The document sources registered in a namespace for Loom to pull its documents from
 * (`knowledge.source.*`), as the repository card and the Library show them: the wire
 * shapes, the last sync in plain words, and the add form. Pure: no I/O, no React.
 */

import { PROVIDER_LABELS } from "./connections";
import { NotAppliedError, notApplied } from "./notApplied";
import { andList, fmtInt, listTimeTitle, momentAhead, relativeTime, sentenceCase, utcDate } from "./format";
import { parseChTime } from "./chTime";
import { ApiError } from "./errors";
import { wieldedRoles } from "./role";
import type { AppState } from "./state";
import type { CascadeCounts } from "../api/assistant";
import { DEFAULT_EVENT_FIELDS, EVENT_FIELDS, type EventKind } from "./discussion";
import { INHERIT, sentTier, type TierCheck, tierLine } from "./environmentTiers";
import type { ContractView, SourceCardSummary } from "../api/catalog";
import type { MailboxVerdict, SourceAssignment } from "../api/knowledgeSources";
import type { AppliedOption } from "../api/knowledge";
import type { SourceProfile } from "./sourceProfile";
import type { AudienceEnrolment } from "./audienceAdmission";
import type { SourceDerivation } from "./sourceDerivation";
import type { KnowledgeSourceArchiveImport } from "./archiveImport";
import type { KnowledgeSourceBoard, KnowledgeSourceProposedBoard } from "./sourceBoards";
import type { KnowledgeSourceUnread } from "./sourceUnread";
import type { MiningChoice, MiningView } from "./decisionMining";
import type { KnowledgeSourceOverlap, KnowledgeSourceWarning } from "./sourceCovering";

/** A file whose write a required regression suite holds, as a source's status lists it. */
export interface HeldDocument {
  source_uri: string;
  suite: string;
  revision: number;
  /** "" for a token narrowed below the namespace, which is served no counts either. */
  state: string;
  passed?: number | null;
  failed?: number | null;
  unavailable?: number | null;
  /** The revision's cases whose pinned evidence changed or is gone, left out of the counts;
   *  absent from a server a release behind. */
  drifted?: number | null;
  /** The hash results are recorded under. */
  content_sha256: string;
}

/** The purge of a rolling source's copies after its credential was revoked. The counts are
 *  the server's once the purge is done (0 before); absent to a signed-in caller, since they
 *  count copies that caller may not read. */
export interface KnowledgeSourceRevocation {
  state: "pending" | "done" | "not_rolling" | "cancelled";
  learned_at: string;
  due_by: string;
  done_at?: string;
  removed?: number;
  purged?: number;
  deferred?: number;
  /** The holds that defer copies ("H-7"); null where the counts are absent, and beside them for a caller without a verified admin grant on the namespace. */
  hold_ids?: string[] | null;
}

/** A source the list no longer shows (a connected source whose account was disconnected)
 *  whose copies are being purged after a revocation of its credential. */
export interface KnowledgeSourceRevoked {
  name: string;
  revocation: KnowledgeSourceRevocation;
}

/** A source's sync state: a request waiting for the worker, and what its last turn did. */
export interface KnowledgeSourceSync {
  /** When `sync_now` asked for a pass the worker has not run yet; "" = none waiting. */
  requested_at: string;
  /** When the worker last finished a turn on the source; "" = never. */
  last_synced_at: string;
  /** ok · failed · rate_limited · credential_invalid · credential_revoked · provider_removed ·
   *  upstream_budget_unavailable · dependency_hold · upstream_disabled · credential_unavailable;
   *  "" = never run, or released by a passing check or probe and not synced since. A source
   *  assigned to a worker subject also answers importing · needs_reconnect · blocked · revoked. */
  status: string;
  /** Only on an assigned source: why it is `blocked` or `failed`; "" on any other status. */
  reason?: string;
  /** Only on an assigned source: when its worker subject last read it without an error. */
  verified_at?: string;
  /** Only on an assigned source: when its copies were last removed because its connection
   *  had not been verified within the deployment's bound; "" = never, and where its turn
   *  counts are withheld (a mirrored assignment, and `syncCountsWithheld`). */
  copies_expired_at?: string;
  /** When a sync pass that lists every document last completed its listing; "" when none
   *  has, and for an assigned source while one has started and not completed and where its
   *  turn counts are withheld; a shared source answers it either way. Absent from an older
   *  server, which answers it for an assigned source alone. */
  last_full_at?: string;
  /** When the source's first complete listing ended, set once; "" until then, and absent
   *  from an older server. */
  first_full_at?: string;
  /** When a change notification last recorded a sync request; answered to a namespace
   *  admin alone, "" for anyone else and when none has, and absent from an older server. */
  last_hint_at?: string;
  /** The share of written documents the notifications' syncs wrote, 0 to 1; null until one
   *  wrote any and for anyone but a namespace admin, absent from an older server. */
  hint_share?: number | null;
  /** Only on an assigned source: how many documents its last full listing no longer
   *  named and did not retire, because they were more than the share one turn may retire;
   *  0 when none is held. Absent from an older server. */
  absent_held?: number;
  /** With `absent_held` above 0: the documents the source held when that listing was
   *  measured, an email thread once; 0 otherwise. Absent from an older server. */
  copies?: number;
  /** With `absent_held` above 0, for a source whose worker puts its documents in
   *  partitions: each partition whose documents were held, judged on its own,
   *  `partition` "" for the pooled documents. Empty otherwise; absent from an older
   *  server. */
  held_partitions?: HeldPartition[];
  /** Only on an assigned source: true while it is not paused, its last turn ended ok or
   *  importing, and nobody verified it for more than a day; its copies are still stored.
   *  Absent from an older server. */
  silent?: boolean;
  /** Only on an assigned source: when its copies stop being served unless its worker
   *  verifies the connection first; a time in the past has happened. Absent from an older
   *  server. */
  copies_withheld_at?: string;
  /** Only on an assigned source: when its copies are deleted unless its worker verifies
   *  the connection first. Absent from an older server. */
  copies_delete_at?: string;
  /** How many copies of an assigned source are withheld now; null or absent for a source
   *  that is not withheld or is past its deletion time. */
  copies_withheld?: number | null;
  /** Only on an assigned source: seconds between its last two turns that ended without an
   *  error, and until the first turn of its second pass the seconds its schedule gives.
   *  Absent from an older server. */
  verified_gap_seconds?: number;
  /** Only on an assigned source: `withhold` or `delete` when its turns arrive less often
   *  than the bound past which its copies are withheld or deleted; "" when neither. Absent
   *  from an older server. */
  outside_bound?: string;
  /** On an assigned source, when its next turn is due ("" while it waits for a person). */
  next_due_at?: string;
  /** On a source whose last turn ended rate_limited, when its upstream budget lets the next
   *  request out; "" otherwise, and absent from an older server. */
  paused_until?: string;
  /** Only on an assigned source: what its reader counted in the last turn that reported it,
   *  by name. Absent from an older server. */
  reader_stats?: Record<string, number>;
  /** Only on an assigned source: true when its worker's field profile changed after copies
   *  were made, so some may hold what the earlier one let leave, until a full listing sends
   *  every document again or finds it current and runs its absence check. Absent from an
   *  older server. */
  profile_changed?: boolean;
  /** Slack only: every change Slack's history shows made before this time is reflected in
   *  Loom; moves about once a day. "" until every channel was read again once; absent from
   *  an older server. */
  slack_changes_reflected_at?: string;
  /** Slack only: every edit of a reply in a thread with a message in the last 7 days made
   *  before this time is reflected; usually about 20 hours behind now. */
  slack_reply_edits_reflected_at?: string;
  /** Slack only: the same for threads quiet for more than 7 days. */
  slack_old_reply_edits_reflected_at?: string;
  /** Slack only: since when every turn found the token revoked; "" while it is not.
   *  Absent from an older server. */
  revoked_since?: string;
  /** With `revoked_since`: when the source's copies are deleted for good unless the token
   *  is rotated first; "" otherwise. Absent from an older server. */
  revoked_purge_at?: string;
  /** Drive only: when the source's rolling window began to apply; "" for a source that is
   *  not rolling and before every server keeps the window. Absent from an older server. */
  rolling_since?: string;
  /** Drive only: the copies derived again before their window ended, since the source
   *  began rolling. Absent from an older server. */
  rederived_total?: number;
  /** Drive only: the audio and video copies handed to transcription again before their
   *  window ended, since the source began rolling. Absent from an older server. */
  rederive_queued?: number;
  /** A shared Drive source in its namespace only: the age in seconds of the oldest copy
   *  within its window, as the governance pass last read it; 0 with none and for every
   *  other source. Absent from an older server. */
  max_derived_age_s?: number;
  /** A shared Drive source in its namespace only, 0 for every other: the copies removed
   *  at their window's end, a day before it, with none derived again, since the source
   *  began rolling. Absent from an older server. */
  purged_unrederived?: number;
  /** The purge a revocation of a rolling source's credential started; null or absent when
   *  none was started, and from an older server. */
  revocation?: KnowledgeSourceRevocation | null;
  /** A page store source that holds its own token: its id pass against its unshare bound;
   *  null or absent for any other source, before its first turn and from an older server. */
  unshare?: KnowledgeSourceUnshare | null;
  /** A recording source that follows Zoom: meetings found deleted or in the trash at Zoom
   *  since its last full listing began, whose copies Loom recorded for removal; those
   *  `store_deleted_held` counts are not removed yet. Null or absent for every other source
   *  and from an older server. */
  store_deleted?: number | null;
  /** A recording source that follows Zoom: copies (transcripts and summaries) of meetings
   *  Zoom deleted or trashed that Loom holds because they are more than it removes at once;
   *  none was removed. Null or absent when none is held, and from an older server. */
  store_deleted_held?: number | null;
  documents_seen: number;
  changed: number;
  removed: number;
  /** Documents not ingested. */
  unconverted: number;
  /** Why, as reason -> documents. */
  unconverted_reasons: Record<string, number>;
  /** A recording source read by scope: its listing's phase (`backfill` until its first
   *  full listing ends, then `full` or `incremental`) and the day its window ends; null or
   *  absent before a first turn and from an older server. */
  window_phase?: "backfill" | "full" | "incremental" | null;
  window_end?: string | null;
  /** A recording or Drive source: its audio and video items handed to transcription and
   *  not yet written as copies; null or absent for every other source and from an older
   *  server. */
  pending_transcription?: number | null;
  /** A source assigned to a worker subject: the rows of a manifest of bucket objects its
   *  last turn handled, by media type (audio, video, any other); 0 or absent for every
   *  other source and from an older server. */
  objects_audio?: number;
  objects_video?: number;
  objects_document?: number;
  /** A source whose copies live in its namespace's mirror: which of
   *  `pending_transcription`, `no_extractor` and `transcription_failed:<code>` its last
   *  turn saw, without counts; null or absent for every other source. */
  transcription_codes?: string[] | null;
  /** The days its listing covers and has listed, the users it walked of those it reads,
   *  those the store does not know, and when it last listed a user's window to its end. */
  days_listed?: number;
  days_total?: number;
  users_walked?: number;
  users_total?: number;
  users_not_found?: number;
  window_advanced_at?: string;
  /** Documents not written because another writer's document holds their address. */
  skipped: number;
  /** Why the turn failed, or what a turn that did not fail noted; "" when neither. */
  error: string;
  /** Which bound cut the last turn short; empty or absent when none did. */
  cut_reason?: string;
  /** The files a required regression suite holds, by address, at most 20. Absent from an
   *  older server and empty for a source whose copies are in a mirror: read as none. */
  checks_held?: HeldDocument[];
  /** How many files a suite holds, the ones `checks_held` does not list included. */
  checks_held_total?: number;
  /** How many values the source's documents hold aside, counted to 201, for a namespace
   *  admin whose read no audience narrows; null for any other caller, for a source whose
   *  copies are in a mirror or when the count could not be read, absent from an older
   *  server. */
  held_now?: number | null;
  /** Credential-shaped values the last turn masked. Absent from an older server. */
  secrets_masked?: number;
  /** Credential-shaped values the last turn held apart behind a placeholder. */
  secrets_held?: number;
  /** Documents the last turn did not write because the source's secret policy refuses
   *  a document that holds a credential-shaped value. */
  documents_refused?: number;
  /** The dependency the source's sync waits for while it does not answer; null or absent
   *  when none is held. */
  dependency_hold?: DependencyHold | null;
  /** The source's failed items by class; null before a turn that read its waits, absent
   *  from an older server. */
  failed_counts?: FailedCounts | null;
  /** Links the last turn stored, tombstoned, refused for an attribute, address or validity
   *  not of its type, and cut at the per-item cap. Absent from an older server; 0 for a
   *  source the server shows no counts of (one that does not take controls). */
  links_written?: number;
  links_retracted?: number;
  links_invalid?: number;
  links_capped?: number;
  /** Links the relation registry refused in the last turn, by reason. */
  links_refused?: Record<string, number>;
  /** `notion` only: the blocks the pages the last turn wrote left out of their copies, by
   *  block type. Empty for other kinds; absent from an older server. */
  skipped_blocks?: Record<string, number>;
  /** A mirrored source's: the embedded parts with their own access, such as a file's
   *  comments not every reader of the file may read, that the copies the last turn wrote
   *  left out. Absent from an older server. */
  parts_left_out?: number;
  /** With `upstream_disabled`: the upstream's reason code, what an admin of the upstream does
   *  and when Loom recorded it; null or absent otherwise. */
  disabled?: UpstreamDisabled | null;
  /** The source's last probe; null before one and for a source not shown to every reader of
   *  its namespace, absent from an older server. */
  probe?: SyncProbe | null;
  /** How current its copies are, by the rule a read's coverage and the catalogue card use:
   *  current · behind · not_syncing · paused · unknown. Only the namespace's source list
   *  sends it, for a source shown to every reader of its namespace: null or absent
   *  otherwise and from an older server. */
  health?: string | null;
  /** Seconds since its last successful pass, or since it was registered when none has
   *  succeeded; null when no time is known. Only the namespace's source list sends it. */
  last_success_age_s?: number | null;
  /** The age its copies may reach before it stops reading current; null with none. Only
   *  the namespace's source list sends it. */
  lag_bound_s?: number | null;
  /** A github source's repositories as its sync turns left them; absent for another kind. */
  repositories?: KnowledgeSourceRepositoryState[];
  /** The machine blocks the last turn's derives ignored, the last 20. Absent from an older
   *  server and empty for a source whose copies are in a mirror: read as none. */
  block_issues?: BlockIssue[];
  /** The links its last turn's writes unfurled, by outcome (`fetched`, `capability_url`,
   *  `not_allowlisted`, `over_limit`, `failed`); absent when that turn unfurled none. */
  unfurl?: Record<string, number>;
  /** Slack, Linear projects and GitHub only: the source's channels, projects or repositories
   *  and boards, failing and behind first, at most 50. Absent from an older server. */
  containers?: KnowledgeSourceContainer[];
  /** How many containers the source has, those not listed included. */
  containers_total?: number;
  /** The name of the container past the source's freshness bound longest (a Linear
   *  project's id); "" when none is, and absent from an older server. */
  lagging_container?: string;
  /** Where the revalidation of a source whose kind reads its copies again stands; null before
   *  its first pass and for a mirrored source, absent from an older server. */
  revalidated?: KnowledgeSourceRevalidation | null;
}

/** The revalidation pass at the end of each sync turn, which reads again, oldest-checked
 *  first, the copies a kind's listing cannot vouch for. */
export interface KnowledgeSourceRevalidation {
  /** When the walk over every copy in progress started; "" while none is. */
  rotation_started_at: string;
  /** When the last walk over every copy ended; "" before the first ends. */
  previous_rotation_ended_at: string;
  /** complete · partial · error; "" before the first. A later server may send another. */
  last_pass: string;
  /** Copies the upstream answered for in the last pass: read again, missing or moved; never a skipped one. */
  last_checked: number;
  /** Copies it retired because the upstream answered them missing. */
  last_retired: number;
  /** Moved copies whose old address it retired. */
  last_moved: number;
  /** Copies, missing or moved, whose retirement it deferred until the legal holds allow it; they stay live. */
  last_held: number;
}

/** One container of a source: a Slack channel, a Linear project, or a GitHub repository or
 *  board, with its own health. */
export interface KnowledgeSourceContainer {
  id: string;
  /** A channel's name, a repository's owner/name or a board's <owner>/projects/<number>
   *  (its id until a turn first records it); a Linear project's id. */
  name: string;
  /** ok · failing · rate_limited · no_access · stopped; a later server may send another. */
  health: string;
  /** A fixed code of why it is not ok; "" when ok. */
  error: string;
  /** Every change in it before this time is in Loom; "" before its first complete read. */
  synced_through: string;
  health_since: string;
  /** When Loom first recorded it; one never read whole is behind from then. */
  first_seen: string;
  /** Sync turns in a row it failed. */
  failures: number;
  /** Its documents given up on (after three failed passes, or at once when refused or too
   *  large), and the first five ids. */
  failing_items: number;
  failing_item_ids: string[];
}

/** How a source's last probe ended. A later server may send another. */
export type ProbeStatus = "ok" | "failed" | "timeout" | "unconfigured" | "skipped";

/** A source's last probe: a passing check that released it, or a scheduled probe while its
 *  last pass failed or its upstream API is turned off. */
export interface SyncProbe {
  /** A `ProbeStatus`, or a status a later server sends. */
  status: string;
  /** When it ended, ISO UTC. */
  at: string;
  /** The probes in a row that failed or timed out; a passing one resets it. */
  failures: number;
  /** A fixed code: credential_invalid, credential_refused, unreachable, rate_limited,
   *  budget_unavailable and the others; "" for none. Never upstream text. */
  reason: string;
}

/** An upstream whose admin turned its API off: no sync runs until an admin acts. */
export interface UpstreamDisabled {
  reason: string;
  action: string;
  at: string;
}

/** A machine block a derive ignored: the item that holds it, its block rule and why. */
export interface BlockIssue {
  address: string;
  block: string;
  /** block_malformed, block_missing_required, block_invalid_enum or block_untrusted. */
  reason: string;
}

/** The link counts of a source's last turn as Coverage lists them, the registry's
 *  refusals by reason in name order. Null for an answer without them, and for a source
 *  that does not take controls (mirrored, worker or connected): the server shows it no
 *  counts, so its zeros are defaults, not a pass that wrote nothing. */
export function linkCounts(
  s: Pick<KnowledgeSource, "kind" | "credential_mode" | "access" | "sync">,
): { counts: [label: string, n: number][]; refused: [reason: string, n: number][] } | null {
  const sync = s.sync;
  if (sync.links_written === undefined || !takesControls(s)) return null;
  return {
    counts: [
      ["Written", sync.links_written ?? 0],
      ["Retracted", sync.links_retracted ?? 0],
      ["Invalid", sync.links_invalid ?? 0],
      ["Capped", sync.links_capped ?? 0],
    ],
    refused: Object.entries(sync.links_refused ?? {})
      .filter(([, n]) => n > 0)
      .sort(([a], [b]) => a.localeCompare(b)),
  };
}

/** The blocks a source's last turn left out of the copies it wrote, by type in name order;
 *  none when it left none out, and for an answer without them. */
export function skippedBlocks(sync: Pick<KnowledgeSourceSync, "skipped_blocks">): [type: string, n: number][] {
  return Object.entries(sync.skipped_blocks ?? {})
    .filter(([, n]) => n > 0)
    .sort(([a], [b]) => a.localeCompare(b));
}

/** A dependency outage holding a source's sync: the next try is at `until`. */
export interface DependencyHold {
  /** embedder · extractor · store · upstream; a later server may send another. */
  dependency: string;
  since: string;
  until: string;
  backoff_s: number;
}

/** A source's failed items: given up for their own failure (`item`), given up while a
 *  dependency did not answer or while an unfinished erasure held back their write
 *  (`dependency`), and waiting for another try (`queued`). */
export interface FailedCounts {
  item: number;
  dependency: number;
  queued: number;
}

/** The failure classes `knowledge.source.sync_now` re-queues with `retry`. */
export type FailureClass = "dependency" | "item";

/** Who reads the copies a source stores, as the server states it in codes. A later server
 *  may send a code this dashboard does not know; `accessRuleWords` words each. */
export interface AccessRule {
  reader_policy: string;
  /** Why nobody reads an `unavailable` source's copies; "" for another policy. */
  reason?: string;
  /** Whether the source stores copies; null when the server does not say. */
  stores_copy?: boolean | null;
  /** Whether a later pass may import documents the items do not name now; null when the
   *  server does not say, or does not show this caller the items. */
  later_matches?: boolean | null;
  /** The provider's shares the permission check does not follow. */
  limits?: string[];
  /** A mirrored source assigned to a worker: the seconds each copy's access list is
   *  trusted, as reads apply it now; null or absent for any other source. */
  permission_lag_bound_s?: number | null;
  /** The source's own bound is above the deployment's cap, which reads apply instead. */
  capped?: boolean;
  /** The age of a copy's access list, in seconds, past which a read asks the source before
   *  serving it; 0 when off. Null or absent for a source that takes none, which is offered
   *  no age. */
  recheck_after_s?: number | null;
  /** A collection-wide source a person acknowledged: when, and the readers it counted.
   *  Null or absent for any other source and from an older server. */
  acknowledged_at?: string | null;
  reader_count?: number | null;
  /** A collection-wide source that takes an acknowledgement: `ok` while it holds a current
   *  one, `ack_due` while it lacks one or a grant widened it since, `declaration_due` while
   *  a worker source has not declared its upstream's rights, `withheld` once either is past
   *  its deadline, when the source serves nothing. Null or absent for a source that takes
   *  none, and from an older server. */
  acknowledgement?: "ok" | "ack_due" | "declaration_due" | "withheld" | null;
  /** Of a source whose acknowledgement is not `ok`: the deadline it is withheld from; null
   *  while it has none yet. */
  acknowledgement_due_at?: string | null;
  /** Of a source with an acknowledgement state: whether it needs one as it stands (its kind,
   *  a declaration of `per_item`, a mapped spec, the mail or ignored access columns its card
   *  names); false only for a worker source that needs it for none of these: one that lacks
   *  nothing but its declaration, or holds only an acknowledgement or a stamp nothing needs
   *  now, which a person's declaration of `none` ends. Null or absent from an older server,
   *  or when the card of a worker source could not be read. */
  acknowledgement_needed?: boolean | null;
  /** Of a collection-wide worker source: its declaration of its upstream's rights, and
   *  when it was made; null while it has none. */
  upstream_rights?: "per_item" | "none" | null;
  upstream_rights_at?: string | null;
  /** On list and inspect, of a declared source: who declared it, the token subject the
   *  audit row of the call that stored it names; null when that row cannot be read. */
  upstream_rights_by?: string | null;
  /** On list and inspect, of a source that takes an acknowledgement: a `public` grant
   *  opens its collection past any reader count. */
  public_grant?: boolean;
}

/** One team of a tracker source of team or workspace items, as its sync turns left it. */
export interface KnowledgeSourceTeam {
  id: string;
  key: string;
  name: string;
  /** ok, private_withheld, not_visible or archived. */
  status: string;
  /** Whether its copies go to the privacy removal: a private team, or a not_visible one
   *  taken as private. */
  private: boolean;
  /** A private team's issues left out at its last full listing; null before one. */
  withheld?: number | null;
  /** The team's copies the caller may read; null to a caller shown its name alone. */
  documents?: number | null;
  /** A source that keeps private teams for their members: fresh, stale or unknown
   *  (`containerStateWords`); "" or absent for any other source. */
  listing_state?: string;
  /** The same source's read of a private team's members, to a caller shown the team in
   *  full: ok, unread or members_over_limit (`containerStateWords`); "" or absent
   *  otherwise. */
  acl_state?: string;
}

/** One repository of a github source, as its sync turns left it. */
export interface KnowledgeSourceRepositoryState {
  /** owner/name, lower-cased. */
  repository: string;
  /** ok, no_access, rate_limited or withdrawn_pending; "" before a turn read it. */
  status: string;
  /** Why it is no_access (http_<status>, unreachable, too_large, bad_answer,
   *  private_unattested, `renamed: <owner/name>`), or withdrawn. */
  reason: string;
  /** With no_access: since when the next page of its listing has kept failing, ISO UTC; ""
   *  while it is not stuck, and absent from an older server. */
  stuck_since?: string;
  /** With `stuck_since`: the size that page failed at last. */
  stuck_size?: number;
  /** With rate_limited: when its reads go on, ISO UTC. */
  reset_at: string;
  /** Its issues and pull requests the source stores. */
  documents: number;
  /** The pull requests among them. Absent from an older server, as are the fields below. */
  pull_documents?: number;
  /** "" while its item does not read pull requests. */
  pulls_status?: "ok" | "backfilling" | "deferred" | "missing_permission" | "";
  /** Where the listing that reads the earlier pull requests goes on from, ISO UTC. */
  backfill_stamp?: string;
}

/** Under a repository whose listing is stuck at a page: what Loom does, and what to do. */
export const STUCK_HINT =
  "Loom retries this page every turn. If the code host reports an outage, use Sync now once it ends. More retries, which your operator sets, only give the page more time at the smallest size, which your operator can also lower.";

const REPOSITORY_STATUS_WORDS: Record<string, string> = {
  ok: "Read",
  no_access: "No access",
  rate_limited: "Rate limited",
  withdrawn_pending: "No longer in the installation",
  "": "Not read yet",
};

/** A repository's status in words: "Stuck" for one whose listing is stuck at a page, which
 *  the wire answers no_access, since the cause is the code host's outage, not access. */
export function repositoryStatusWords(r: KnowledgeSourceRepositoryState): string {
  if (r.stuck_since) return "Stuck";
  return REPOSITORY_STATUS_WORDS[r.status] ?? r.status;
}

/** Since when a repository's listing is stuck, and the size its next page fails at; "" when
 *  it is not. */
export function stuckLine(r: KnowledgeSourceRepositoryState): string {
  if (!r.stuck_since) return "";
  const since = listTimeTitle(r.stuck_since) || r.stuck_since;
  return `Stuck since ${since}: its next page fails at size ${r.stuck_size ?? 0}`;
}

/** One repository's line in a source's details: its status in words, why, and its copies,
 *  with the pull requests among them. */
export function repositoryLine(r: KnowledgeSourceRepositoryState): string {
  const parts = [repositoryStatusWords(r)];
  if (r.reason) parts.push(r.reason);
  if (r.status === "rate_limited" && r.reset_at) parts.push(`until ${listTimeTitle(r.reset_at) || r.reset_at}`);
  const copies = `${fmtInt(r.documents)} ${r.documents === 1 ? "copy" : "copies"}`;
  const pulls = r.pull_documents ?? 0;
  parts.push(
    pulls ? `${copies}, ${fmtInt(pulls)} of them ${pulls === 1 ? "a pull request" : "pull requests"}` : copies,
  );
  return parts.join("; ");
}

const TEAM_STATUS_WORDS: Record<string, string> = {
  ok: "Read",
  archived: "Archived; its issues are still read",
  private_withheld: "Private: its issues are left out",
  not_visible: "Not visible to the key: its copies stay",
};

/** One team's line in a source's details: its status in words, then its counts, then how
 *  a source that keeps private teams for their members read its lists. A team the key no
 *  longer sees is taken as private when `private` says so, and its copies go. */
export function teamLine(t: KnowledgeSourceTeam): string {
  let words = TEAM_STATUS_WORDS[t.status] ?? t.status;
  if (t.status === "not_visible" && t.private) {
    words = "Not visible to the key: taken as private; its copies are removed";
  } else if (t.status === "ok" && t.private) {
    words = "Private: its issues are read";
  }
  const parts = [words];
  if (t.documents != null) parts.push(`${fmtInt(t.documents)} ${t.documents === 1 ? "copy" : "copies"}`);
  if (t.withheld != null) parts.push(`${fmtInt(t.withheld)} ${t.withheld === 1 ? "issue" : "issues"} withheld`);
  if (t.acl_state) parts.push(containerStateWords(t.acl_state));
  if (t.listing_state && t.listing_state !== "fresh") parts.push(containerStateWords(t.listing_state));
  return parts.join("; ");
}

/** One channel of a slack source, as list, inspect, a check and a probe answer it. */
export interface KnowledgeSourceChannel {
  /** The channel's id (C…). */
  id: string;
  /** Its name without '#'; "" before a probe or a sync read it. */
  name: string;
  /** ok, channel_private, channel_external, archived, not_in_channel or channel_not_found,
   *  or mining_pending_notice for a channel read and not mined until an admin confirms a
   *  notice that says a model reads it (`MINING_PENDING_NOTICE`); a later build may answer
   *  another. */
  status: string;
  /** When reading started, ISO UTC; "" in a probe's answer. */
  read_from: string;
  /** The UTC day ("YYYY-MM-DD") reading reaches back to: the backfill window before
   *  `read_from`, or the source retention's cut-off when later; "" in a probe's answer and
   *  absent from an older server. */
  read_floor?: string;
  /** The oldest UTC day Slack returned for the channel in its last completed walk; "" before
   *  one. */
  oldest_seen?: string;
  /** Stored copies older than what Slack still returns, kept, as that walk counted them. */
  beyond_api_window?: number;
  /** A channel the follow or propose item holds: pending_notice, reading, stopped,
   *  follow_capped or overlap, or one the propose item offered that waits for an admin's
   *  confirmation (proposed) or, confirmed, for a person to add the app (awaiting_member);
   *  "" or absent for a channel the source names. */
  follow?: string;
  /** With `follow`: the item that holds the channel, follow or propose; absent from an
   *  older server. */
  origin?: string;
  /** With `follow`: when the item first matched the channel, when it began to wait for its
   *  notice, when its notice was confirmed and when the propose item offered it, ISO UTC;
   *  "" when not. */
  followed_since?: string;
  pending_since?: string;
  confirmed_at?: string;
  proposed_since?: string;
  /** The step left before a confirmed offer is read: add the app to the channel, or, the
   *  app in it, the next sync pass, or a place under the follow limit once a pass found
   *  none. */
  hint?: string;
  /** The channel's copies the caller may read, as last counted; null or absent when not
   *  counted, and for an admin shown a private channel by name alone. */
  documents?: number | null;
  /** A source of private channels kept for their members: fresh, stale or unknown
   *  (`containerStateWords`); "" or absent for any other source. */
  listing_state?: string;
  /** The same source's read of the channel's members, to a caller shown the channel in
   *  full: ok, unread or members_over_limit (`containerStateWords`); "" or absent before
   *  the first read, for any other source and for anyone else. */
  acl_state?: string;
}

/** A Slack source's follow item and how its last resolution went, as list and inspect
 *  answer it to a caller shown the items; null without a follow item. */
export interface KnowledgeSourceFollow {
  include: string[];
  exclude: string[];
  resolved_at: string;
  read: string;
  /** The channels waiting for their notice, and since when the longest has waited. */
  pending: number;
  oldest_pending_since: string;
  skipped_count: number;
  skipped: string[];
  overlap: string[];
}

/** A Slack source's propose item and its last listing of the workspace's public channels,
 *  as list and inspect answer it; null without a propose item. The counts are an admin's:
 *  0 for any other reader. */
export interface KnowledgeSourcePropose {
  include: string[];
  exclude: string[];
  listed_at: string;
  read: string;
  /** The offers waiting for a confirmation, the confirmed ones waiting for the app, and
   *  the confirmed ones the app is in that a sync pass left waiting for a place under the
   *  follow limit (absent from an older server). */
  proposed: number;
  awaiting: number;
  awaiting_place?: number;
  /** The matching channels the follow limit left no place to offer. */
  skipped_count: number;
}

/** Documents by item type, as a retention preview and a pending change count them. */
export interface RetentionByType {
  meeting_transcript?: number;
  slack_thread?: number;
  slack_channel_day?: number;
  other_document?: number;
}

/** A recording source's Zoom check: Loom asked Zoom about each transcript it holds, the
 *  evidence deleting what Zoom deleted is turned on against. `stale`: done more than 7 days
 *  ago. A later server may send another state. The counts are null where the caller's
 *  labels may hide a transcript of the namespace. */
export interface StoreCheck {
  state: "none" | "running" | "done" | "failed" | "stale" | (string & {});
  checked: number | null;
  total: number | null;
  missing_at_store: number | null;
  started_at?: string | null;
  finished_at?: string | null;
  usable_until?: string | null;
  error: string;
}

/** What a retention change deletes for good when it applies, counted as of `as_of`. */
export interface WouldDelete {
  /** Every count is null when `counts_withheld`. */
  documents: number | null;
  by_type: RetentionByType | null;
  decisions_deleted: number | null;
  restorable: false;
  decisions_kept: number | null;
  /** False past 5,000 documents: the decision counts are then lower bounds. */
  decisions_exact: boolean | null;
  /** Counted documents under a legal hold: namespace admins only. */
  documents_on_hold?: number | null;
  /** Chat threads kept with their newer messages that lose those past retention, every
   *  earlier version included; held threads are counted in shortened_on_hold. */
  shortened?: number | null;
  /** Chat threads under a legal hold that lose them when the hold is released: namespace
   *  admins only. */
  shortened_on_hold?: number | null;
  unknown_time: number | null;
  /** The caller's labels may hide a document of the namespace: no count is answered, the
   *  hash binds the change alone, and applying it takes the typed confirm. */
  counts_withheld?: boolean;
  as_of: string;
  expires_at: string;
  preview_sha256: string;
  /** Turning deletion of what Zoom deleted on: the check these documents come from. */
  store_check?: StoreCheck | null;
}

/** A confirmed change that deletes a source's documents when its hour has passed.
 *  `previous`, `next` and `confirmed_by` are answered to a namespace admin alone. */
export interface PendingChange {
  id: string;
  /** retention, store_check, or rule:<rule id> (rule alone for a non-admin); a later
   *  server may send another. */
  cause: string;
  deletes_at: string;
  /** Both null where the caller's labels may hide a document of the namespace. 0 for a
   *  change that found nothing when it was confirmed: in an org with labelled documents
   *  every change that may delete waits its hour, and deletes what it reaches then. */
  documents: number | null;
  by_type: RetentionByType | null;
  previous?: Record<string, unknown> | null;
  next?: Record<string, unknown> | null;
  confirmed_by?: string | null;
}

/** One active exclusion rule, as list and inspect answer a namespace admin. */
export interface RuleOut {
  rule_id: string;
  /** title_contains, participant, meeting, occurrence, thread, document, author, label,
   *  container, path_prefix or min_length; "unreadable" for a rule the server could not
   *  read; a later server may send another. */
  kind: string;
  /** The kind's typed value; {} when unreadable. */
  value: Record<string, string>;
  /** Why the rule exists; a document rule's note is the excluded document's title. */
  note: string;
  created_by: string;
  created_at: string | null;
  /** Stored items the rule deleted for good. Each count is null where the caller's labels
   *  may hide a document of the namespace. */
  removed: number | null;
  /** Items it kept out of the store's current listing window. */
  excluded: number | null;
  unchecked: number | null;
  /** The id of its pending change; "" when none. */
  pending_change: string;
}

/** A stored item an exclusion rule matches, as a rule preview samples it. */
export interface RuleSample {
  title: string;
  /** A recording's topic, or a Slack message's first line; "" otherwise. */
  first_line: string;
  item_time: string | null;
  matched_field: string;
  matched_text: string;
}

/** What one added or removed exclusion rule matches among the stored items. */
export interface RulePreview {
  /** The rule's position in `add`; null for a removal. */
  index: number | null;
  /** A removed rule, the stored rule an added one repeats, or on a call that wrote, the id
   *  an added rule was written under. */
  rule_id: string;
  kind: string;
  /** Stored items the rule deletes whole; null when `counts_withheld`. */
  matches: number | null;
  /** Stored items some, not all, of whose messages it matches; null when `counts_withheld`. */
  partial: number | null;
  /** The first 20 matches; none when `counts_withheld`. */
  sample: RuleSample[];
  /** Stored items the rule cannot be decided on, and why; they stay. Null when
   *  `counts_withheld`. */
  unchecked: { count: number; reason: string } | null;
  /** The caller's labels may hide a stored item of the namespace: the preview counts
   *  nothing and the rule takes the typed confirm. */
  counts_withheld?: boolean;
  /** name_only, over_half; a later server may send another. */
  warnings: string[];
  /** A document rule on a recording transcript: its series' meeting id; "" otherwise. */
  meeting_id: string;
}

/** The retention that deletes a source's documents first. */
export interface EffectiveRetention {
  days: number;
  owner: "source" | "namespace" | "org";
  clock: "item_time" | "ingest_time";
}

/** A reader option's value: a word, a number, a switch, or one level of those by name. */
type ReaderOptionLeaf = string | number | boolean;
export type ReaderOptions = Record<string, ReaderOptionLeaf | Record<string, ReaderOptionLeaf> | null>;

/** A source's upstream budget as the budget store holds it, answered to a namespace admin
 *  alone. `state`: "ok", "throttled" (a rate limit in the last 24 hours), "paused" or
 *  "unknown" (no request yet); a later server may send another. */
export interface KnowledgeSourceRate {
  state: string;
  /** Requests a second: declared (an admin's, else the upstream's documented rate),
   *  learned from rate limits, and let out now; null for none. */
  declared_rps: number | null;
  learned_rps: number | null;
  rate_rps: number | null;
  /** When the budget lets the next request out, ISO UTC to the second: the instant the
   *  sync status names. "" when not paused. */
  paused_until: string;
  rate_limited_24h: number;
}

/** A namespace admin's declared upstream rate for a source, as stored; null for none. */
export interface KnowledgeSourceRateBudget {
  declared_rps: number | null;
  burst: number | null;
  /** A rate per method class of the kind's client, such as a chat method. */
  classes: Record<string, number>;
}

/** The contract a table or push source is read under, and whether the checks of its last
 *  turn passed. A failed check's name and what it found reach a namespace admin alone: ""
 *  to anyone else. */
export interface KnowledgeSourceTableContract {
  contract: number;
  /** "table" or "push"; "namespace" or "per_document"; "column", "snapshot" or
   *  "listing". A later server may send a value this dashboard does not know. */
  kind: string;
  access: string;
  deletion_mode: string;
  permission_lag_s: number | null;
  /** When the turn reported it, ISO 8601. */
  checked_at: string;
  /** null when the reader ran no check. */
  kit_passed: boolean | null;
  kit_check: string;
  kit_detail: string;
}

/** How far a source's current listing has come (`progress` of `knowledge.source.list` and
 *  `.inspect`). `scope` `admitted`: a source whose copies only some readers may read,
 *  shown to one who is no platform administrator: only the documents they may read, which
 *  only the catalogue counts. Every count is null where the server knows none. */
export interface KnowledgeSourceProgress {
  engine: string;
  scope?: "all" | "admitted";
  pages_listed?: number | null;
  documents_done?: number | null;
  documents_total_estimate?: number | null;
  /** Documents the source's passes wrote in the last hour. */
  rate_per_hour?: number | null;
  items_done?: number | null;
  items_total?: number | null;
  listing_started_at?: string;
  /** "" while the listing runs. */
  listing_ended_at?: string;
}

export interface KnowledgeSource {
  /** The source's own environment tier, absent when it takes the deployment's, and its
   *  check against the deployment's; both absent while neither states one. A held source's
   *  `sync` reads `blocked` with `tier_mismatch`. */
  tier?: string | null;
  tier_check?: TierCheck | null;
  /** Whether an active legal hold names the source, the holds that do, the source's
   *  documents any hold preserves, and per cause the deletions of its documents that wait
   *  on a hold: answered to a namespace admin alone. */
  on_hold?: boolean;
  hold_ids?: string[];
  documents_on_hold?: number;
  deferred_deletions?: Record<string, number> | null;
  /** True when the admin's labels may hide a document of the namespace: the documents a
   *  hold preserves count only those they read, and `deferred_deletions` is left out. */
  hold_counts_withheld?: boolean | null;
  /** True when the caller's labels may hide a document of the namespace, or could not be
   *  read: the counts the source's retention, rules, store check and turn maps make over
   *  every document were not made, so `retention_pending`, `retention_unknown_time`,
   *  `excluded_items` and `time_precision_counts` read 0 or {} and the others null. Of a
   *  source assigned with namespace access, its sync block's turn counts and held files
   *  then read 0 or empty, its access and unread counts are left out and its progress
   *  names no figure; of a shared source, its sync block keeps only its times, status,
   *  holds and health (`syncCountsWithheld`). Inspect's `retirements` and the mining
   *  view's counts and spend are withheld too. Absent otherwise and from an older server. */
  counts_withheld?: boolean | null;
  /** Days after an item's own time its copy is deleted for good (0: none), and what that
   *  reaches: "discussions" or "all", "" for a source whose copies live elsewhere. Absent
   *  from an older server. */
  retention_days?: number;
  retention_scope?: string;
  /** The retention that deletes its documents first; null for none. */
  effective_retention?: EffectiveRetention | null;
  /** Documents past retention not deleted yet, and documents in scope with no item time
   *  (never deleted by retention), as of the source's last governance pass. */
  retention_pending?: number;
  retention_unknown_time?: number;
  /** Confirmed changes that delete documents when their hour has passed. */
  pending_changes?: PendingChange[];
  /** True when Loom could not read the stored retention: the values above are then the
   *  defaults, not what was saved. */
  retention_unreadable?: boolean;
  /** A recording source: whether citations of its transcripts carry the Zoom share link;
   *  false for any other source, absent from an older server. */
  recording_links?: boolean;
  /** A recording source: whether Loom deletes its copies of transcripts Zoom deleted;
   *  false for any other source, absent from an older server. */
  follow_store?: boolean;
  /** A recording source's Zoom check, answered to a namespace admin alone. */
  store_check?: StoreCheck | null;
  /** The table or push contract an assigned source's last turn reported, while the source
   *  stays on the profile that turn ran; null before then and for any other source, absent
   *  from an older server. */
  table_contract?: KnowledgeSourceTableContract | null;
  /** A recording source: whether its credential reads meeting participants, and when
   *  "unavailable", the scope it lacks; "" for any other source. */
  participants?: "" | "available" | "unavailable";
  missing_scope?: string;
  /** A recording source: each option its credential cannot serve, with the scope it
   *  lacks, as its last sync pass found; absent from an older server. */
  missing_scopes?: KnowledgeSourceMissingScope[];
  /** Active exclusion rules by kind, and the items they kept out of the store's current
   *  listing window by rule kind: served to every reader, absent from an older server. */
  rule_counts?: Record<string, number>;
  excluded_items?: Record<string, number>;
  /** The active exclusion rules with their values and notes: a namespace admin alone; null
   *  or absent to anyone else. */
  rules?: RuleOut[] | null;
  name: string;
  /** The source's id, as `source.state_changed` webhook events name it; absent from an
   *  older server. */
  source_id?: string;
  kind: string;
  /** "shared", "connected", "crawl" or "worker"; a later build may write another, which
   *  this one serves no action for but Retire. A worker source is paused, resumed,
   *  refreshed and retired, a registration's selection is edited, and the subject that
   *  assigned an assigned source edits its assignment and accepts the loss of the copies
   *  a held retirement keeps (`sourceActions`). */
  credential_mode: string;
  /** Who connected a connected source, as the server answers its verified owner and the
   *  place's administrators; "" or absent to anyone else. */
  owner_subject?: string;
  /** The caller is the verified owner of a connected source or of a source worker's
   *  registration; false for a source assigned to a worker subject. */
  owned_by_caller?: boolean;
  /** Whether the source's sync is paused, as every reader of the place is answered.
   *  Absent from a server that pauses none. */
  paused?: boolean;
  /** "namespace" or "mirrored"; a later build may write another. */
  access: string;
  /** Who reads the source's copies; absent from an older server. */
  access_rule?: AccessRule | null;
  /** A source assigned to a worker subject, answered to a namespace admin alone: copies
   *  whose access list is past the source's bound now (left out when they could not be
   *  counted), documents its last turn could not store for want of a list, and those its
   *  worker kept back because the server stored no lists or took no files. Absent to
   *  anyone else. */
  access_stale?: number | null;
  access_missing?: number | null;
  withheld_n1?: number | null;
  /** Of a mail source, to a namespace admin alone: each mailbox it names with the guard's
   *  verdict, decided on the worker's last report. Absent to anyone else and for any other
   *  source. */
  mailboxes?: MailboxVerdict[];
  /** Of a mail source, to a namespace admin alone: the line its card shows for its terms,
   *  in the server's words, printed unchanged. */
  mail_terms_line?: string | null;
  /** The ids and filters the source reads, in the form that names ids per kind; {} when
   *  an item has no place in it. Never a credential. */
  config: Record<string, unknown>;
  /** What the source reads, one object per item with its `type`; absent from an older
   *  server. */
  items?: Record<string, unknown>[];
  /** The file kinds a gdrive source reads, or the data sets a tracker source's teams read
   *  between them; absent from an older server. */
  include?: string[];
  /** A slack source's channels, its days of earlier threads and the notice to post in
   *  them; absent on any other source and from an older server. */
  channels?: KnowledgeSourceChannel[];
  /** A slack source's follow item; null without one, absent from an older server. */
  follow?: KnowledgeSourceFollow | null;
  /** A tracker source's teams, in name order, as far as the caller is shown them, and how
   *  many in all; absent on any other source. */
  teams?: KnowledgeSourceTeam[];
  teams_total?: number;
  /** A slack source's propose item; null without one, absent from an older server. */
  propose?: KnowledgeSourcePropose | null;
  /** A slack source's days of earlier threads; an assigned source's first-run window, null
   *  when it reads every item. 0 reads nothing from before the source was added. */
  backfill_days?: number | null;
  /** The backfill window in days, or the source retention when shorter, which counts back
   *  from today, not from a channel's `read_from`; each channel's `read_floor` is the day it
   *  reads back to. */
  read_floor_days?: number | null;
  notice?: string;
  /** A slack source's opt-out reaction, the emoji name without colons; "" when none and on
   *  any other kind, absent from an older server. */
  optout_reaction?: string;
  /** What the source's document writes do with a credential-shaped value; "" follows the
   *  deployment default. Absent from an older server. */
  secret_policy?: string;
  /** How many allow patterns the source keeps; the patterns are not answered. */
  secret_allow_pattern_count?: number;
  /** A chat source, to a namespace admin: the authors left out of its copies, member and
   *  bot ids and `answer_app` for posts whose metadata event type is `loom_answer`; null or
   *  absent otherwise. */
  exclude_authors?: string[] | null;
  /** Who may publish rows drawn from the source's items; `off` for a mirrored source whose
   *  controls could not be read or store a disclosure value this build does not write,
   *  which `degraded` names (`disclosure_unread`); absent from an older server. */
  disclosure?: "declassify_role" | "off";
  created_by: string;
  created_at: string;
  sync: KnowledgeSourceSync;
  /** Only on a source assigned to a worker subject: the subject whose token syncs it, the
   *  reader that worker runs, and the subject that assigned it, which alone changes it.
   *  Absent or "" on any other. */
  worker_subject?: string;
  reader?: string;
  /** Only on an assigned source: the reader profile's options as its worker last reported
   *  them; null before the first turn that reports them, absent from an older server. */
  reader_options?: ReaderOptions | null;
  managed_by?: string;
  /** Only on an assigned source: the most documents it imports. */
  max_documents?: number;
  /** Only on an assigned source: the start of the address of every copy it keeps; ""
   *  on any other. Absent from an older server. */
  uri_prefix?: string;
  /** How many documents the source's exclusion list keeps out of it; 0 for a source with
   *  no list and for a list the server cannot read. Absent from an older server. */
  excluded?: number;
  /** Whether decisions are mined from the source's documents; false on a mirrored source,
   *  which is never mined, and on a rolling Drive source until an admin turns mining on for
   *  it. An assigned source reads its controls' switch. Absent from an older server. */
  mine_decisions?: boolean;
  /** The source's decision mining, to a caller shown its sync block: the one view the
   *  card's Decision mining block prints. Absent from an older server. */
  mining?: MiningView | null;
  /** A shared source of a native kind's options, to a caller shown its items; null for a
   *  source that takes none, absent from an older server. */
  kind_options?: KnowledgeSourceKindOptions | null;
  /** The document item types the stored author-tag choice covers; null when
   *  `kind_options` is. */
  author_tag_types?: string[] | null;
  /** gdrive: when an org admin recorded the content owner's written permission (ISO UTC);
   *  "" with none and to a caller not shown the items, absent from an older server. */
  terms_attested_at?: string;
  /** Whether removing the source deletes every copy it wrote for good: an active rolling
   *  source once every replica purges a removal's copies. Absent from an older server. */
  removal_purges?: boolean;
  /** The source's contract: its words, bounds, terms and each data set's mode; null when
   *  the server could not read it, absent from an older server. */
  contract?: ContractView | null;
  /** How far the source's current listing has come, as the server shows it to this
   *  caller; null or absent from a server that does not report it. */
  progress?: KnowledgeSourceProgress | null;
  /** What the source's last complete full listing did not read, to a namespace admin: null
   *  before one was recorded, when it could not be read, and to anyone else; absent from a
   *  server that does not count it. */
  unread?: KnowledgeSourceUnread | null;
  /** Only on a source worker's registration: how it reads, its refresh interval and how
   *  many resources it selected, as the server answers every reader of the place. Null or
   *  absent on any other source, and on a registration the server cannot read. */
  worker?: {
    mode: "live" | "snapshot" | "selected_refresh";
    interval_seconds?: number | null;
    resource_count?: number;
    /** The worker and profile it runs on, answered to its owner with the writer role and
     *  to a namespace administrator. */
    worker_id?: string | null;
    profile_digest?: string;
    /** The owner's account on that profile, answered to that owner alone. */
    connection_id?: string | null;
    /** How its last turn ended, when, and when a refresh request that waits was made:
     *  answered to its owner with the writer role and to a namespace administrator, ""
     *  to them when nothing is recorded yet; null or absent to anyone else. */
    status?: string | null;
    last_synced_at?: string | null;
    requested_at?: string | null;
    /** When a turn last read a resource early because its server said it had changed:
     *  answered as the state above is, "" when no turn did; absent from an older server. */
    hinted_at?: string | null;
    /** The registration's id, which a replacement of its selection names, and whether
     *  other members read it through their own accounts: answered to its owner with the
     *  writer role alone, by a server that replaces selections. */
    source_id?: string | null;
    team_access?: boolean | null;
    /** The selected resource ids in stored order: to that owner, on inspect alone. */
    resources?: string[] | null;
  } | null;
  /** Its upstream budget, answered to a namespace admin alone; absent for anyone else,
   *  when the budget store did not answer and from an older server. */
  rate?: KnowledgeSourceRate | null;
  /** The reference extractors its link profile runs, on list alone; absent from an older
   *  server. */
  extractors?: SourceExtractor[];
  /** The re-derivation of its stored items after a change of its link profile. */
  derivation?: SourceDerivation | null;
  /** Its unresolved-reference report, on a list read with `unresolved` by a namespace
   *  admin; absent otherwise, and for a source whose links are not checked. */
  unresolved?: UnresolvedReport | null;
}

/** One reference extractor a source's link profile runs, with what it did since this
 *  version first ran. */
export interface SourceExtractor {
  id: string;
  version: number;
  /** default: a rule Loom ships; deployment: one the profile holds inline. A later server
   *  may answer another. */
  origin: string;
  matched: number;
  linked: number;
  /** What it did not assert, by reason. */
  dropped: Record<string, number>;
  /** The items its scan stopped short in, so the rest of each went unread; absent from an
   *  older server. */
  read_in_part?: number;
  /** How its links are read (strong or lead), to a namespace admin; its labels and
   *  interval are the Link audits screen's, over the samples the admin can read. Absent
   *  for anyone else, from an older server, or while the audit is unread. */
  serving?: string | null;
}

/** A reference extractor Loom ships, which a profile names as `{default: id}`. */
export interface ExtractorDefault {
  id: string;
  version: number;
}

/** What a namespace's list answer says of one source's reference extractors and of the
 *  ones the server ships; null for what an older server answers none of. */
export interface ExtractorListing {
  extractors: SourceExtractor[] | null;
  defaults: ExtractorDefault[] | null;
}

/** The list answer's listing of the source `name`'s extractors. */
export function extractorListing(
  list: Pick<KnowledgeSourceList, "sources" | "extractor_defaults">,
  name: string,
): ExtractorListing {
  const entry = list.sources.find((s) => s.name === name);
  return { extractors: entry?.extractors ?? null, defaults: list.extractor_defaults ?? null };
}

/** The mining switch's label: on the card's Decision mining block, the add form's mining
 *  control, and a not-applied line that names `mine_decisions`. */
export const MINE_DECISIONS_LABEL = "Mine decisions from these documents";
/** What the switch does, under it. */
export const MINE_DECISIONS_HELP =
  "Off: the documents are still copied and searched, and no decision is saved from them. Decisions already saved stay.";

/** A shared source of a native kind's options; each null takes the kind's default. */
export interface KnowledgeSourceKindOptions {
  /** Whether the source's documents are tagged `author:<name>` from their stamped author. */
  author_tags?: boolean | null;
  /** gdrive: whether each file's copy ends with its comments; absent from an older server. */
  include_comments?: boolean | null;
  /** gdrive: the rolling window in days; absent from an older server. */
  rolling_days?: number | null;
  /** gdrive: whether a copy is derived again before its window ends; absent from an older
   *  server. */
  rolling_rederive?: boolean | null;
  /** notion: the longest, in seconds, a page unshared from the integration is still
   *  served; absent from an older server. */
  unshare_bound_s?: number | null;
  /** slack: who reads the copies of the private channels it reads; absent for public channels. */
  private_channels?: { access: PrivateAccess } | null;
  /** slack: a person stated that the namespace's readers are its private channels' audience. */
  audience_attested?: boolean | null;
  /** github: a person stated that the namespace's readers are its private repositories'
   *  audience; an entry answers it `true` once stored. */
  private_repositories_attested?: boolean | null;
  /** linear, team or workspace items: keep an archived issue, marked archived, or retire
   *  it; an entry answers the stored value, `keep` by default, and an older server none. */
  archived?: ArchivedChoice | null;
  /** linear, team or workspace items: who reads the copies of the private teams' issues;
   *  null or absent leaves private teams out. Set when the source is added. */
  private_teams?: { access: PrivateAccess } | null;
  /** linear: a person attested that every reader of the namespace may read the private
   *  teams' issues (`PRIVATE_TEAMS_ATTESTATION`); an entry answers it `true` once stored. */
  private_teams_attested?: boolean | null;
  /** github: title patterns whose open boards of the repositories' owners are proposed for
   *  approval, at most BOARD_RULES_MAX; absent from an older server. */
  board_rules?: string[] | null;
  /** github, and linear team or workspace items: the fields of each issue's history shown as
   *  History turns after its comments (`EVENT_FIELDS` of the kind); an entry answers the stored
   *  list, the kind's default when none is stored, and an older server none. [] reads no
   *  history. */
  issue_event_fields?: string[] | null;
  /** gdrive: an org admin's terms attestation, sent as `{reference}` (`""` withdraws it);
   *  always null in an answer, which says when in `terms_attested_at`. */
  terms_attestation?: { reference: string } | null;
}

/** Who reads a private slack source's copies: each channel's current members, or every
 *  reader of the namespace. Set when the source is added. */
export type PrivateAccess = "members" | "namespace";

/** A tracker source's archived issues: kept, marked archived (the default), or retired. */
export type ArchivedChoice = "keep" | "retire";

/** The author-tag choice on the add form and the item editor: `default` sends nothing and
 *  the kind's default applies. */
export type AuthorTagsChoice = "default" | "on" | "off";
export const AUTHOR_TAGS_LABEL = "Author tags";
const AUTHOR_TAGS_ON =
  "On: each document is tagged author:<name>, the person who created it, and documents already copied are retagged.";
const AUTHOR_TAGS_SET: readonly { value: AuthorTagsChoice; label: string }[] = [
  { value: "on", label: "On" },
  { value: "off", label: "Off" },
];

/** The kind default's label and help: a github source's issue threads are tagged unless set
 *  off, any other kind's documents only when set on. */
export function authorTagsDefault(kind: string): { label: string; help: string } {
  return kind === "github"
    ? { label: "Kind default (on for issues)", help: `${AUTHOR_TAGS_ON} Kind default: on for issues.` }
    : { label: "Kind default", help: `${AUTHOR_TAGS_ON} Kind default: no author tag.` };
}

/** The choices offered: a stored value cannot be set back to the kind's default (an
 *  update keeps what it does not send), so only a source with none offers it. */
export function authorTagsChoices(kind: string, stored: AuthorTagsChoice = "default") {
  return stored === "default"
    ? [{ value: "default" as const, label: authorTagsDefault(kind).label }, ...AUTHOR_TAGS_SET]
    : [...AUTHOR_TAGS_SET];
}

export function authorTagsChoice(options: KnowledgeSourceKindOptions | null | undefined): AuthorTagsChoice {
  const stored = options?.author_tags;
  return stored === true ? "on" : stored === false ? "off" : "default";
}

/** The `kind_options` a choice sends: none for the kind's default. */
export function authorTagsBody(choice: AuthorTagsChoice): { kind_options?: { author_tags: boolean } } {
  return choice === "default" ? {} : { kind_options: { author_tags: choice === "on" } };
}

export const COMMENTS_LABEL = "Comments";
export const COMMENTS_HELP =
  "Each file's copy ends with its comments and their replies, at most 500. A file takes the change at its next write.";

/** A shared Drive source's comments choice as stored; null: no checkbox, for another kind,
 *  a source that takes no options, or a server that does not answer the choice. */
export function commentsChoice(s: Pick<KnowledgeSource, "kind" | "kind_options">): boolean | null {
  const stored = s.kind === "gdrive" ? s.kind_options?.include_comments : undefined;
  return typeof stored === "boolean" ? stored : null;
}

/** The least and most days of a rolling Drive source's window, and the window of one that
 *  sets none. */
export const ROLLING_DAYS_MIN = 2;
export const ROLLING_DAYS_MAX = 30;
export const ROLLING_DEFAULT_DAYS = 28;
export const ROLLING_DAYS_LABEL = "Rolling window (days)";
export const ROLLING_DAYS_HELP = `${ROLLING_DAYS_MIN} to ${ROLLING_DAYS_MAX} days. Each copy is derived again before it is this old.`;
export const ROLLING_DAYS_PROBLEM = `Rolling window: ${ROLLING_DAYS_MIN} to ${ROLLING_DAYS_MAX} days.`;
export const ROLLING_REDERIVE_LABEL = "Re-derive copies within the window";
export const ROLLING_REDERIVE_HELP =
  "On: each copy is fetched and derived again before its window ends. Off: no copy is derived again; one changes only when its file does.";
/** Why a rolling source whose copies each have their own readers has no mining switch. */
export const ROLLING_NOT_MINED = "Off: rolling sources whose items each have their own readers are not mined";
/** The shortest window a rolling source is mined with: the server refuses mining below it. */
export const ROLLING_MINING_MIN_DAYS = 4;
/** What the mining switch of a rolling source does, under it. */
export const ROLLING_MINING_HELP = `On: decisions and what is derived from them are purged with the window, even when confirmed. Needs a window of at least ${ROLLING_MINING_MIN_DAYS} days.`;
/** A rolling source's mining, in its details. */
export const ROLLING_MINED_LINE = "On: decisions purged with the window, even when confirmed";
/** Who reads the decisions mined from a source whose copies each have their own readers. */
export const PER_ITEM_MINING_LINE =
  "Decisions mined from this source are read only by the people each item's list admits.";
/** The access of a source whose copies are each read through their own list. */
const PER_ITEM_ACCESS: ReadonlySet<string> = new Set(["mirrored", "observed"]);

/** Whether the decisions mined from `s` are read only by the people each item's list
 *  admits: a mirrored or observed source, which no connected account is among the mined. */
export function minesPerItem(s: { access: string; credential_mode: string }): boolean {
  return PER_ITEM_ACCESS.has(s.access) && s.credential_mode !== "connected";
}
/** A connected or crawl Drive source's window: the defaults, which it cannot change. */
export const ROLLING_DEFAULT_LINE = `Copies re-derived before they are ${ROLLING_DEFAULT_DAYS} days old: the default for this source type`;

/** The kinds whose sources are rolling, as the server's `rolling.rolling_kind` reads each
 *  kind's spec (tests/unit/test_rolling_domain.py keeps the two equal). */
export const ROLLING_KINDS: readonly string[] = ["gdrive"];

/** Whether a source derives each copy again within a rolling window: every source of a
 *  rolling kind the sync writes, not one assigned to a worker subject. */
export function isRolling(s: Pick<KnowledgeSource, "kind" | "worker_subject">): boolean {
  return ROLLING_KINDS.includes(s.kind) && !s.worker_subject;
}

/** A shared Drive source's window as stored; null for any other source, one that keeps no
 *  window, and from a server that does not answer it. */
export function rollingChoice(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "kind_options">,
): { days: number; rederive: boolean } | null {
  const days = isRolling(s) ? s.kind_options?.rolling_days : undefined;
  if (typeof days !== "number") return null;
  return { days, rederive: s.kind_options?.rolling_rederive !== false };
}

/** The most days of an attested Drive source's window: the attestation lifts the terms'
 *  30-day limit (`rolling.MAX_ATTESTED_DAYS`). */
export const ROLLING_DAYS_ATTESTED_MAX = 365;

/** The days field's help on an attested source that keeps no window. */
export const ROLLING_NO_WINDOW_HELP = `No window: copies are kept with no age limit. Set ${ROLLING_DAYS_MIN} to ${ROLLING_DAYS_ATTESTED_MAX} days to derive each copy again before it is that old.`;

/** A shared Drive source's window as its edit form holds it: `rollingChoice`, or no days on
 *  an attested source that keeps no window, whose empty field a value fills to start one
 *  (re-derived, the server's default); null for a source with no window to set. */
export function rollingForm(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "kind_options" | "terms_attested_at">,
): { days: number | null; rederive: boolean } | null {
  const choice = rollingChoice(s);
  if (choice !== null || !isRolling(s) || s.kind_options == null || !termsAttested(s)) return choice;
  return { days: null, rederive: true };
}

/** The most days a source's window may be: `ROLLING_DAYS_MAX`, or with a terms attestation
 *  `ROLLING_DAYS_ATTESTED_MAX`. */
export function rollingDaysMax(attested: boolean): number {
  return attested ? ROLLING_DAYS_ATTESTED_MAX : ROLLING_DAYS_MAX;
}

/** The days field's help and problem lines for a source with or without an attestation. */
export function rollingDaysHelp(attested: boolean): string {
  if (!attested) return ROLLING_DAYS_HELP;
  return `${ROLLING_DAYS_MIN} to ${ROLLING_DAYS_ATTESTED_MAX} days: a terms attestation lifts the ${ROLLING_DAYS_MAX}-day limit. Each copy is derived again before it is this old.`;
}
export function rollingDaysProblem(attested: boolean): string {
  return `Rolling window: ${ROLLING_DAYS_MIN} to ${rollingDaysMax(attested)} days.`;
}

/** Whether the days field holds a window a source may set; `attested`: the source holds a
 *  terms attestation. */
export function rollingDaysValid(text: string, attested = false): boolean {
  const t = text.trim();
  if (!/^\d+$/.test(t)) return false;
  const n = Number(t);
  return n >= ROLLING_DAYS_MIN && n <= rollingDaysMax(attested);
}

/** Whether a source holds a terms attestation, as its entry says. */
export function termsAttested(s: Pick<KnowledgeSource, "terms_attested_at">): boolean {
  return !!s.terms_attested_at;
}

/** Whether a source's copies are under a rolling window, as the server's `rolling_of`
 *  reads it: a rolling source that sets `rolling_days`, or holds no terms attestation. */
export function underWindow(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "kind_options" | "terms_attested_at">,
): boolean {
  return isRolling(s) && (typeof s.kind_options?.rolling_days === "number" || !termsAttested(s));
}

/** A Drive source's terms, as its details say them: the limit on how long a derived copy
 *  is kept, or no limit since the day an org admin attested the content owner's
 *  permission. "" for any other source, and to a caller not shown its options, whose
 *  entry says nothing of an attestation. */
export function termsLine(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "kind_options" | "terms_attested_at">,
): string {
  if (!isRolling(s) || s.kind_options == null) return "";
  return s.terms_attested_at
    ? `No limit (attested ${utcDate(s.terms_attested_at)})`
    : `Derived copies kept at most ${ROLLING_DAYS_MAX} days`;
}

/** Whether `s` is a source a terms attestation may be recorded on: a Drive source read with
 *  the namespace's shared credential. */
export function takesTermsAttestation(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "credential_mode" | "access">,
): boolean {
  return isRolling(s) && s.credential_mode === "shared" && s.access === "namespace";
}

/** What sets the smallest unshare bound a source holds: its sync turns, or its rate budget. */
export type UnshareBinds = "turns" | "rate";

/** A page store source's id pass against its unshare bound, as its sync turns left it. */
export interface KnowledgeSourceUnshare {
  bound_s: number;
  /** When the last id pass ended; "" before one did. */
  last_pass_at: string;
  /** Seconds since then; null before one did. */
  pass_age_s: number | null;
  /** The page ids the last pass's search returned: every page the integration shares. */
  listed: number;
  /** The pages the source stores, and the smallest bound it holds for them and its listing:
   *  its sync turns' and its rate budget's. */
  pages: number;
  smallest_bound_s: number;
  /** What sets that smallest bound: the sync turns, or the rate budget for the pages an id
   *  pass lists. */
  binds: UnshareBinds;
  /** Stored pages left to a later pass: past the last pass's lookups, or after a failed lookup. */
  deferred: number;
  /** Pages retired past the bound, every pass counted. */
  missed: number;
}

/** A page store source's unshare bound, in seconds, as the server takes it. */
export const UNSHARE_BOUND_MIN_S = 900;
export const UNSHARE_BOUND_MAX_S = 604_800;
export const UNSHARE_BOUND_LABEL = "Unshare bound";
export const UNSHARE_BOUND_HELP =
  "Up to 7 days, and at least twice the server's sync interval plus four times its longest sync pass (1 h 10 min by default). A page unshared from the integration stops being served within this time; a shorter bound spends more of the source's rate budget.";
export const UNSHARE_BOUND_PROBLEM = "Unshare bound: 15 min to 7 days, in whole hours and minutes.";

/** `seconds` in hours and minutes: `2 h 30 min`, `2 h`, `45 min`; seconds under one. */
export function hoursMinutes(seconds: number): string {
  if (seconds < 60) return `${Math.max(0, Math.floor(seconds))} s`;
  const minutes = Math.floor(seconds / 60);
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (!h) return `${m} min`;
  return m ? `${fmtInt(h)} h ${m} min` : `${fmtInt(h)} h`;
}

/** A shared page store source's unshare bound as stored; null for any other source, and
 *  from a server that does not answer it. */
export function unshareBoundOf(s: Pick<KnowledgeSource, "kind" | "kind_options">): number | null {
  const bound = s.kind === "notion" ? s.kind_options?.unshare_bound_s : undefined;
  return typeof bound === "number" ? bound : null;
}

/** A bound in seconds as the hours and minutes fields show it; empty for none. */
export function unshareFields(seconds: number | null): { hours: string; minutes: string } {
  if (seconds === null) return { hours: "", minutes: "" };
  return { hours: String(Math.floor(seconds / 3600)), minutes: String(Math.floor((seconds % 3600) / 60)) };
}

/** The unshare bound the hours and minutes fields hold, in seconds; null for text that is
 *  no whole number or a bound out of range. An empty field reads as 0. */
export function unshareSeconds(hours: string, minutes: string): number | null {
  const [h, m] = [hours.trim() || "0", minutes.trim() || "0"];
  if (!/^\d+$/.test(h) || !/^\d+$/.test(m)) return null;
  const seconds = Number(h) * 3600 + Number(m) * 60;
  return seconds >= UNSHARE_BOUND_MIN_S && seconds <= UNSHARE_BOUND_MAX_S ? seconds : null;
}

/** An update's refusal of an unshare bound below the smallest the source holds. */
export interface CadenceRefusal {
  /** The smallest bound it holds, in seconds. */
  smallest_s: number;
  binds: UnshareBinds;
}

/** That refusal from an update's error; null for any other error, and for a refusal that
 *  does not say what sets the smallest bound. */
export function cadenceRefusal(error: unknown): CadenceRefusal | null {
  if (!error || typeof error !== "object" || !("detail" in error)) return null;
  const detail = (error as { detail: Record<string, unknown> }).detail ?? {};
  if (detail.reason !== "cadence_unmeetable" || typeof detail.smallest_s !== "number") return null;
  if (detail.binds !== "turns" && detail.binds !== "rate") return null;
  return { smallest_s: detail.smallest_s, binds: detail.binds };
}

/** What the form says of that refusal, naming what sets the smallest bound. */
export function cadenceRefusalLine({ smallest_s, binds }: CadenceRefusal): string {
  const smallest = hoursMinutes(smallest_s);
  const held =
    binds === "turns"
      ? `The server's sync turns hold an unshare bound of ${smallest} at the least`
      : `This source's rate budget holds an unshare bound of ${smallest} at the least for the pages an id pass lists`;
  return `${held}. Set at least ${smallest}.`;
}

/** A page store source's unshare bound, for its details: the bound, the last id pass's age
 *  and the pages left to a later pass, and a warning naming what sets the smallest bound
 *  the source holds once it passes the bound; null for any other source. */
export function unshareLine(s: { sync?: { unshare?: KnowledgeSourceUnshare | null } | null }): {
  text: string;
  warn: string;
} | null {
  const held = s.sync?.unshare;
  if (!held) return null;
  const age = held.pass_age_s;
  const deferred = held.deferred;
  const text = [
    hoursMinutes(held.bound_s),
    age === null ? "no id pass yet" : `last id pass ${hoursMinutes(age)} ago`,
    ...(deferred > 0 ? [`${fmtInt(deferred)} ${deferred === 1 ? "page" : "pages"} left to a later pass`] : []),
  ].join(" · ");
  if (held.smallest_bound_s <= held.bound_s) return { text, warn: "" };
  // A pass lists every page the integration shares, which can be more than the source stores.
  const listing = Math.max(held.pages, held.listed);
  const smallest =
    held.binds === "turns"
      ? "the server's sync turns hold"
      : `this source's rate budget holds for the ${fmtInt(listing)} pages an id pass lists`;
  const warn = `The unshare bound ${hoursMinutes(held.bound_s)} is below the smallest ${smallest} (${hoursMinutes(held.smallest_bound_s)}).`;
  return { text, warn };
}

/** A rolling source's window, for its details: whether copies are derived again within it,
 *  how many were and how many media copies were handed to transcription again; a connected
 *  or crawl source's defaults. "" for any other. */
export function rollingLine(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "kind_options" | "credential_mode"> & {
    sync?: Pick<KnowledgeSourceSync, "rederived_total" | "rederive_queued"> | null;
  },
): string {
  if (!isRolling(s)) return "";
  const choice = rollingChoice(s);
  const total = s.sync?.rederived_total ?? 0;
  const queued = s.sync?.rederive_queued ?? 0;
  const count =
    (total ? `; ${fmtInt(total)} re-derived` : "") +
    (queued ? `; ${fmtInt(queued)} handed to transcription again` : "");
  if (choice === null) return s.credential_mode === "shared" ? "" : `${ROLLING_DEFAULT_LINE}${count}`;
  if (!choice.rederive) return `${fmtInt(choice.days)}-day window; copies are not re-derived`;
  return `Copies re-derived before they are ${fmtInt(choice.days)} days old${count}`;
}

/** How long ago a copy `seconds` old was derived: whole days, hours under a day. */
function derivedAgo(seconds: number): string {
  const days = Math.floor(seconds / 86_400);
  if (days > 0) return `${fmtInt(days)} ${days === 1 ? "day" : "days"} ago`;
  const hours = Math.floor(seconds / 3_600);
  if (hours > 0) return `${hours} ${hours === 1 ? "hour" : "hours"} ago`;
  return "under an hour ago";
}

/** A rolling source's copies as the governance pass last read them: how old the oldest
 *  is, and how many were removed at their window's end with none derived again; "" before
 *  it read any. A strict source derives none again, so its removed copies are only said
 *  to have reached their window's end. */
export function rollingAgeLine(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "kind_options"> & {
    sync?: Pick<KnowledgeSourceSync, "max_derived_age_s" | "purged_unrederived"> | null;
  },
): string {
  const age = s.sync?.max_derived_age_s ?? 0;
  const purged = s.sync?.purged_unrederived ?? 0;
  const strict = rollingChoice(s)?.rederive === false;
  const parts: string[] = [];
  if (age > 0) parts.push(`Oldest copy derived ${derivedAgo(age)}`);
  if (purged > 0) {
    parts.push(`${fmtInt(purged)} removed ${strict ? "at their window's end" : "before they were re-derived"}`);
  }
  return parts.join("; ");
}

/** A document a source wrote, as knowledge.source.inspect lists it. */
export interface KnowledgeSourceDocument {
  source_uri: string;
  title: string;
  /** As a document entry answers it, to a namespace admin alone. */
  on_hold?: boolean;
  hold_ids?: string[];
  source_revision: string;
  ingested_at: string;
  /** The upstream's id of the document, as an exclusion of it keeps it; "" for a mirrored
   *  source's document. Absent from an older server. */
  document_id?: string;
  /** The document's source date (a meeting's start, a file's last change); "" when
   *  unknown or, for a mirrored source, before its turn map exists. Absent from an older
   *  server. */
  item_time?: string;
  /** How precisely its turn map places its turns: "turn", "marker", "section", or "" for
   *  none yet (or a document that is no meeting or chat) and for a reader not shown the
   *  source's details. Absent from an older server. */
  time_precision?: string;
}

/** How a source's documents were retired and removed over a window of days, as
 *  knowledge.source.inspect answers it to an admin of the namespace. */
export interface SourceRetirements {
  days: number;
  /** Per mechanism and cause: the documents removed, purged or waiting on a legal hold, and
   *  when the newest was recorded. The mechanism is "" for records that name none. */
  counts: { mechanism: string; cause: string; count: number; last_at: string }[];
  /** The newest retirement a listing decided in the window. */
  last_listing?: {
    at: string;
    pass_id: string;
    listing_count: number;
    listing_digest: string;
    /** "" for a source that runs under no reader profile. */
    profile_digest: string;
    retired: number;
  } | null;
}

/** The words for each way a retirement is decided; an unknown one reads as itself. */
export const MECHANISM_WORDS: Record<string, string> = {
  listing: "Absent from a complete listing",
  lookup: "Its own lookup answered gone",
  feed: "Reported gone by the worker",
  scope_change: "Left what the source reads",
  retention: "Retention passed",
  rule: "Matched an exclusion rule",
  privacy_exclusion: "On the exclusion list",
  opt_out: "Opted out",
  source_removed: "The source was removed",
  revocation: "Access revoked or expired",
  erasure: "Erased",
  "": "Not recorded",
};

/** How a retirement was decided, in words. */
export function mechanismWords(mechanism: string): string {
  return MECHANISM_WORDS[mechanism] ?? mechanism;
}

/** The first characters of a digest, as the Retirements panel shows it; "none" for none. */
export function digestPrefix(digest: string): string {
  return digest ? digest.slice(0, 8) : "none";
}

/** An observed source's presenters and listing, as inspect answers them to an
 *  administrator of its namespace. */
export interface KnowledgeSourceObserved {
  /** People presenting their own account to the source. */
  presenters: number;
  /** Presenters whose last complete listing is past the bound, or who have none. */
  stale: number;
  /** People admitted once the source's rate can list them at its cadence. */
  waiting: number;
  /** Presenters whose first listing has not completed. */
  in_progress: number;
  /** Seconds between two listings of each presenter. */
  cadence_s: number;
  /** The smallest cadence the source's rate meets for every presenter and waiting person. */
  smallest_cadence_s: number;
  /** Listing requests a day the presenters' own accounts send at the cadence, estimated. */
  listing_requests_per_day: number;
}

/** The Presenters row of an observed source's Who reads, one line each. */
export function observedLines(o: KnowledgeSourceObserved): string[] {
  const people = (n: number) => `${n.toLocaleString()} ${n === 1 ? "person" : "people"}`;
  const lines = [`${people(o.presenters)} presenting their own account`];
  if (o.in_progress) lines.push(`${o.in_progress.toLocaleString()} still on their first listing`);
  if (o.stale) {
    lines.push(`${o.stale.toLocaleString()} past the listing bound: they read nothing until their next listing`);
  }
  if (o.waiting) lines.push(`${people(o.waiting)} waiting until the source's rate can list them`);
  lines.push(
    `Each listed every ${durationWords(o.cadence_s)} (the rate meets ${durationWords(o.smallest_cadence_s)} at the ` +
      `least) · about ${o.listing_requests_per_day.toLocaleString()} listing requests a day`,
  );
  return lines;
}

/** knowledge.source.inspect: the source and the documents it wrote. */
export interface KnowledgeSourceDetail extends KnowledgeSource {
  documents: KnowledgeSourceDocument[];
  /** The source's card: its description, tags, authority grade and archive, whether its
   *  documents are derived, and to a namespace admin its item descriptions and tags and the
   *  id of its owner webhook, "" for none. Absent from an older server, and null when the
   *  cards could not be read. */
  card?: Partial<SourceCardSummary> | null;
  /** What the subject that assigned a source wrote for it, answered to that subject alone:
   *  the host's connection and its generation, the approved profile, how the items are
   *  read and whether a pass asks only for changes. Null or absent to anyone else. */
  assignment?: {
    ref: string;
    generation: number;
    profile_digest: string;
    selection: string;
    changed_since: boolean;
  } | null;
  /** Whether the read check holds a current listing of the provider's permissions:
   *  "fresh", "stale" or "unknown". The server answers a connected source's to its owner,
   *  and that of a shared or crawl source those permissions decide to the place's
   *  administrators; "" to anyone else and for any other source; absent from an older
   *  server. A later server may send a code this dashboard does not know; `evidenceWords`
   *  words each. */
  permission_evidence?: string;
  /** Of a connected page store or tracker source, to its owner: the items its last complete
   *  pass did not store because a shared source of the same upstream holds them and admits
   *  the owner, who reads them there. Null or absent before such a pass counted them, to
   *  anyone else, for any other source and from an older server; the Coverage section shows
   *  it above 0 only. */
  covered?: number | null;
  /** To a caller shown the source's details: the items it and each other registration of
   *  its upstream both hold, the most first; a count of copies read per item, a shared
   *  source's own or the other registration's, goes to a platform admin alone. Null or
   *  absent before a pass counted them, to anyone else and from an older server. */
  overlaps?: KnowledgeSourceOverlap[] | null;
  /** Of an observed source, to an administrator of its namespace: its presenters, cadence
   *  and listing requests, counts only. Null or absent for any other source and caller,
   *  and from an older server. */
  observed?: KnowledgeSourceObserved | null;
  /** To a caller shown the source's details: why an administrator keeps it beside another
   *  registration of its upstream; "" for none, absent from an older server. */
  duplicate_reason?: string;
  /** The documents the source's exclusion list keeps out of it, in the order they were
   *  excluded; [] for a source with no list and for a list the server cannot read.
   *  Absent from an older server. */
  exclusions?: KnowledgeSourceExclusion[];
  /** Its declared upstream rate, answered to a namespace admin for a source that takes
   *  one; absent for anyone else, for a crawl source and from an older server. */
  rate_budget?: KnowledgeSourceRateBudget | null;
  /** Decisions mined from its documents that the cascade retired, deleted for good or kept
   *  after their document was removed. Absent from an older server. */
  cascade?: CascadeCounts;
  /** Decisions mined from its live documents: those a removal would retire and those a
   *  person stands behind (approximate: an edit by a person is not read). Absent from an
   *  older server. */
  decisions?: { unfrozen: number; frozen: number };
  /** Its meeting and chat documents by the time precision of their turn maps: `turn`,
   *  `marker`, `section`, and `pending` for those with no map (an older build's transcript
   *  the backfill has not reached, or a document whose map write failed). {} for a source
   *  with none, for a mirrored source and for a reader not shown its details; absent from an
   *  older server. */
  time_precision_counts?: Record<string, number>;
  /** How its documents were retired and removed over the days it names, answered to an
   *  admin of the namespace (never for a source whose copies live in a mirror); absent for
   *  anyone else, from an older server, and with `counts_withheld`, as they count every
   *  document the source's turns retired or listed. */
  retirements?: SourceRetirements | null;
  /** Its `reads_as` mapping: each bot identity label with the principals (`user:<email>`,
   *  `group:<name>`) a bot declaring it reads the copies as. Answered to the namespace's
   *  admins alone; null or absent for a source that maps none and to anyone else. */
  reads_as?: Record<string, string[]> | null;
  /** The `user:` targets of `reads_as` Loom now knows as a person, which admit no bot;
   *  answered with `reads_as`. */
  reads_as_person?: string[] | null;
  /** The `user:` targets of `reads_as` whose lookup failed, which admit no bot until a lookup
   *  answers; answered with `reads_as`, absent from an older server. */
  reads_as_unchecked?: string[] | null;
  /** Its stored link profile with this server's defaults, answered for every source the
   *  server syncs; absent for a worker source, when the stored profile could not be read
   *  (`degraded` names `profile_unread`) and from an older server. */
  profile?: SourceProfile;
  /** The stored profile's version, 0 while none is stored; absent as `profile` is. */
  profile_version?: number;
  /** What the server could not read for this answer, each `<op>: <effect> (<reason>)`.
   *  Absent when it read everything, and from an older server. */
  degraded?: string[];
  /** Where a mirrored source's group entries find their members; null for any other
   *  source, absent from an older server. */
  group_evidence?: SourceGroupEvidence | null;
  /** To a namespace admin, for a source read per item: the bots enrolled on it and the team
   *  each answers ([] for none); null to anyone else, absent from an older server. */
  audience_admission?: AudienceEnrolment[] | null;
  /** Up to five of a chat source's archive import jobs, newest first: its open job, a
   *  preview waiting for its confirm and those that changed last. Answered to a namespace
   *  admin; [] for anyone else and for another kind; absent from an older server. */
  archive_imports?: KnowledgeSourceArchiveImport[];
  /** A github source, to a caller shown its details: each board its repository items
   *  select, in board order; [] otherwise, and absent from an older server. */
  boards?: KnowledgeSourceBoard[];
  /** With board rules: the boards they propose, as the last listing of the owners' boards
   *  found them. */
  proposed_boards?: KnowledgeSourceProposedBoard[];
  /** The matching boards left out of `proposed_boards`, past the room the source's board
   *  cap leaves. */
  proposals_capped?: number;
  /** Its unfurl option as its writes apply it now, on a source that takes one
   *  (`takesUnfurl`); absent with none stored and from an older server. */
  unfurl?: UnfurlView | null;
}

/** `server/knowledge/api/models_sources.py::KnowledgeSourceGroupEvidenceShown`. With
 *  `org`, the namespace's admin is also told the org's identity source as [namespace,
 *  name] (null when none is designated, and to anyone else) and when its last complete
 *  turn started ("" before the first). */
export interface SourceGroupEvidence {
  mode: "source" | "org";
  authoritative_directory: boolean;
  identity_source: [string, string] | null;
  identity_read_at: string;
}

/** The Access line for a source's group evidence: where its group entries find their
 *  members, and with the org's directory the identity source it reads, as the server
 *  answered it. */
export function groupEvidenceLine(evidence: SourceGroupEvidence): string {
  if (evidence.mode === "source") return "Group entries admit the members this source reads.";
  const how = evidence.authoritative_directory ? " by group id or address" : " by group id";
  const base = `Group entries admit the members of the org directory's group${how}`;
  if (!evidence.identity_source) return `${base}.`;
  const [namespace, name] = evidence.identity_source;
  return `${base}, read from ${name} in ${namespace}.`;
}

export const NO_IDENTITY_SOURCE_LINE = "No identity source is designated, so group entries admit nobody.";

/** Whether the Access tab tells the place's administrator that org evidence admits nobody
 *  because no identity source is designated. The server names the identity source only to
 *  that administrator, so for anyone else a null one says nothing. */
export function noIdentitySource(evidence: SourceGroupEvidence, admin: boolean): boolean {
  return admin && evidence.mode === "org" && !evidence.identity_source;
}

/** This deployment's unfurl settings: the most a source may set. */
export interface UnfurlLimitsView {
  per_item: number;
  timeout_s: number;
  max_chars: number;
}

/** A source's unfurl option as stored, answered to a namespace admin so an edit starts
 *  from it; a null limit takes the deployment's. */
export interface UnfurlStoredView {
  hosts: string[];
  per_item: number | null;
  timeout_s: number | null;
  max_chars: number | null;
  key_patterns: string[];
}

/** A source's unfurl option: its hosts and each limit as in force. `readable` false: the
 *  stored option cannot be read and nothing is unfurled; `active` false: the per-item limit
 *  in force is 0. */
export interface UnfurlView {
  hosts: string[];
  per_item: number;
  timeout_s: number;
  max_chars: number;
  key_pattern_count: number;
  limits: UnfurlLimitsView;
  readable: boolean;
  active: boolean;
  stored?: UnfurlStoredView | null;
}

/** One group of a source's unresolved references: its checked links of one relation to
 *  one container of one target scheme. `samples` are target addresses of its unresolved
 *  links, as the server lists them. */
export interface UnresolvedGroup {
  relation: string;
  /** `issue`, `https://<host>`, or "" for an address without one. */
  scheme: string;
  /** The address up to its last `/`: "" for one whose only `/` is its first character. */
  container: string;
  links: number;
  unresolved: number;
  /** In a scheme the source declares unresolvable: counted apart, never looked up. */
  unresolvable: number;
  samples: string[];
}

/** The links a source's items assert whose target the reader cannot read. */
export interface UnresolvedReport {
  links: number;
  unresolved: number;
  unresolvable: number;
  /** The most unresolved first; the totals count every group. */
  groups: UnresolvedGroup[];
  /** More groups than `groups` lists. */
  truncated: boolean;
  /** When the check last ended a lap of the namespace's links; null before its first lap
   *  and for a source with no checked link. */
  checked_at: string | null;
  /** False while the first walk of the namespace's links runs: what it has not reached is
   *  in no count. */
  complete: boolean;
}

export interface KnowledgeSourceList {
  sources: KnowledgeSource[];
  /** Request fields a server a release behind did not apply. */
  ignored_args?: string[] | null;
  /** Request fields the answer served otherwise, with why: `unresolved` for a caller who
   *  is not a namespace admin. */
  applied?: AppliedOption[];
  /** Whether this deployment runs the sync worker. */
  enabled: boolean;
  /** False where add would refuse the namespace; absent from an older server. */
  accepts_sources?: boolean;
  /** False where the operator turned add and rotate off; absent from an older server. */
  self_service?: boolean;
  /** Whether a slack source may read private channels here, for a caller who may add
   *  sources; whether the namespace is restricted is `namespace.get`'s. Absent from an
   *  older server. */
  slack_private_channels?: boolean;
  /** Whether a slack source of private channels may keep them for each channel's members
   *  here: the deployment also runs sign-in and mirrored sources, on and ready. Absent from
   *  an older server. */
  slack_private_channel_members?: boolean;
  /** Whether a tracker source may keep its private teams for each team's members here,
   *  for a caller who may add sources: the deployment runs sign-in and mirrored sources, on
   *  and ready. Absent from an older server. */
  linear_private_team_members?: boolean;
  /** How many of the namespace's assigned sources lost their copies to the age bound
   *  within seven days, how many are silent and how many have withheld copies; absent
   *  from an older server. */
  copy_counts?: CopyCounts;
  /** The purges of sources `sources` no longer lists, while they run; absent from an
   *  older server. */
  revoked_sources?: KnowledgeSourceRevoked[];
  /** The reference extractors Loom ships, sorted by id; absent from an older server. */
  extractor_defaults?: ExtractorDefault[] | null;
  /** The facet fields the namespace's active sources declare, by name, each with its
   *  declared value types and `masked` when its class is one the caller's access does not
   *  include; null when they could not be read, absent from an older server. */
  facet_fields?: { field: string; types: string[]; masked?: boolean }[] | null;
  /** The most fields one search counts; absent from a server that counts none. */
  facet_count_fields_max?: number | null;
}

/** What a place's source list offers a source added there: a tracker source's private
 *  teams kept for each team's members, and a chat source's private channels of a
 *  restricted place, kept for each channel's members or not. */
export interface SourceSwitches {
  teamMembers: boolean;
  slackPrivateChannels: boolean;
  slackPrivateChannelMembers: boolean;
}

/** The switches a source list answers; each is off where an older server answers none. */
export function sourceSwitches(
  list: Pick<
    KnowledgeSourceList,
    "linear_private_team_members" | "slack_private_channels" | "slack_private_channel_members"
  >,
): SourceSwitches {
  return {
    teamMembers: list.linear_private_team_members === true,
    slackPrivateChannels: list.slack_private_channels === true,
    slackPrivateChannelMembers: list.slack_private_channel_members === true,
  };
}

/** A place whose source list is not read: nothing private is offered. */
export const NO_SOURCE_SWITCHES: SourceSwitches = {
  teamMembers: false,
  slackPrivateChannels: false,
  slackPrivateChannelMembers: false,
};

export interface CopyCounts {
  /** Of the sources whose `copies_expired_at` the list shows. */
  expired_sources_week: number;
  silent_sources: number;
  /** Absent from an older server. */
  withheld_sources?: number;
}

/** What the Sources toggle adds to its name while sources have withheld copies: "1 source
 *  has withheld copies"; "" at zero and when the server sent no count. */
export function withheldSourcesWords(counts: CopyCounts | null | undefined): string {
  const n = counts?.withheld_sources ?? 0;
  if (n <= 0) return "";
  return n === 1 ? "1 source has withheld copies" : `${n} sources have withheld copies`;
}

/** What the Sources toggle adds to its name while sources hold a retirement: "1 holds a
 *  retirement". It counts the listed sources whose row draws the held line, an assigned
 *  source with `absent_held` above 0, so the mark and the rows agree; "" at zero. */
export function absentHeldSourcesWords(
  sources: readonly Pick<KnowledgeSource, "kind" | "worker_subject" | "managed_by" | "sync">[],
): string {
  const n = sources.filter((s) => isAssignedSource(s) && absentHeldLine(s.sync) !== "").length;
  if (n <= 0) return "";
  return n === 1 ? "1 holds a retirement" : `${n} hold a retirement`;
}

/** The line above a namespace's sources: how many are silent and how many lost their
 *  copies this week, each sentence only when its count is above zero; "" when both are
 *  zero or the server sent no counts. */
export function copyCountsLine(counts: CopyCounts | null | undefined): string {
  const sources = (n: number) => `${n} ${n === 1 ? "source" : "sources"}`;
  const lines: string[] = [];
  if ((counts?.silent_sources ?? 0) > 0)
    lines.push(`${sources(counts?.silent_sources ?? 0)} not verified for more than a day.`);
  if ((counts?.expired_sources_week ?? 0) > 0)
    lines.push(`Copies expired this week: ${sources(counts?.expired_sources_week ?? 0)}.`);
  return lines.join(" ");
}

/** What a silent source's row says: for how many whole days nobody verified it, counted
 *  from its creation when it never was; "" for a source that is not silent. */
export function silentLine(sync: KnowledgeSourceSync, createdAt: string, now: Date = new Date()): string {
  if (sync.silent !== true) return "";
  const since = parseChTime(sync.verified_at) ?? parseChTime(createdAt);
  const days = since ? Math.max(Math.floor((now.getTime() - since.getTime()) / 86_400_000), 1) : 1;
  return `Not verified for ${days} ${days === 1 ? "day" : "days"}`;
}

/** What a source's row says of the purge a credential revocation started: when it is
 *  due while it runs, when it ended, and the copies a legal hold defers with the holds, or
 *  that the counts are withheld where the server leaves them out (a signed-in caller).
 *  "" when none was started, for a source that was not rolling, whose copies are retired
 *  as any revoked source's are, and for a purge cancelled because the source read its
 *  upstream again. */
export function revocationLine(sync: Pick<KnowledgeSourceSync, "revocation">): string {
  const r = sync.revocation;
  if (!r) return "";
  if (r.state === "pending") return `Purging after revocation, due ${listTimeTitle(r.due_by)}`;
  if (r.state !== "done") return "";
  const purged = `Purged ${listTimeTitle(r.done_at)}`;
  if (r.removed == null) return `${purged}; counts withheld`;
  const deferred = r.deferred ?? 0;
  if (deferred <= 0) return purged;
  const ids = r.hold_ids ?? [];
  const holds = ids.length ? `${ids.length === 1 ? "hold" : "holds"} ${ids.join(", ")}` : "legal holds";
  return `${purged}; ${deferred} ${deferred === 1 ? "copy" : "copies"} deferred by ${holds}`;
}

/** What the list says of each source it no longer shows whose copies a revocation purges:
 *  "<name>: Purging after revocation, due <time>"; [] for none and from an older server. */
export function revokedSourceLines(revoked: KnowledgeSourceRevoked[] | null | undefined): string[] {
  return (revoked ?? []).flatMap((r) => {
    const line = revocationLine(r);
    return line ? [`${r.name}: ${line}`] : [];
  });
}

/** What an assigned source's access counts say to a namespace admin, as `loom knowledge
 *  source list` words them: each part only when its count is above zero; "" when every
 *  count is zero or the server answered none (any other caller). */
export function accessCountsLine(
  source: Pick<KnowledgeSource, "access_stale" | "access_missing" | "withheld_n1">,
): string {
  const parts: string[] = [];
  const stale = source.access_stale ?? 0;
  const missing = source.access_missing ?? 0;
  const kept = source.withheld_n1 ?? 0;
  if (stale > 0) parts.push(`${stale} copies withheld because their access list is older than its bound`);
  if (missing > 0) parts.push(`${missing} documents not stored because they have no usable list`);
  if (kept > 0) parts.push(`${kept} kept back by the worker`);
  return parts.join("; ");
}

export interface KnowledgeSourceProbe {
  documents: number;
  /** More than `documents` match: the count is a lower bound. */
  more: boolean;
  sample: string[];
  checked?: number;
  sampled?: boolean;
  /** A slack source's channels as probed, and whether its token names people: with
   *  "unavailable", `missing_scope` is the first scope it lacks. */
  channels?: KnowledgeSourceChannel[];
  participants?: "" | "available" | "unavailable";
  missing_scope?: string;
  /** A recording source: each option the token cannot serve, with the scope it lacks;
   *  the participant scope stays in `missing_scope`. Absent from an older server. */
  missing_scopes?: KnowledgeSourceMissingScope[];
  /** A recording source read by scope: the people whose meetings it reads; `documents`
   *  then counts the newest month of the first of them. Null otherwise. */
  users?: number | null;
  /** A recording account: `users` may count excluded people past the account's first
   *  users page, so the dry run says "about". Absent from an older server. */
  users_estimated?: boolean;
  /** A github source's repositories as probed. */
  repositories?: KnowledgeSourceRepository[];
  /** A github probe's checklist, one line a step in the order it ran; absent for another
   *  kind and from an older server. */
  checks?: KnowledgeSourceCheckLine[];
}

/** A github source's repository as its probe found it: GitHub's id, whether it is private,
 *  and whether the installation lists it. */
export interface KnowledgeSourceRepository {
  repository: string;
  id: number;
  private: boolean;
  installed: boolean;
}

/** What turning a repository's pull requests off removes: its `n` stored pull requests and
 *  their links, which turning them back on reads again. */
export function pullsOffLine(repository: string, n: number): string {
  const stored = n === 1 ? "1 stored pull request" : `${fmtInt(n)} stored pull requests`;
  return `Turning pull requests off removes ${stored} of ${repository} and their links. Turning them back on reads them again.`;
}

/** How the reading of a repository's pull requests stands, under its switch and its line
 *  in the source's details; "" when every one is read or none is asked for. */
export function pullsStatusLine(state: KnowledgeSourceRepositoryState | undefined): string {
  const since = state?.backfill_stamp ? ` (listed up to ${state.backfill_stamp.slice(0, 10)} so far)` : "";
  switch (state?.pulls_status) {
    case "missing_permission":
      return "Pull requests not read: the GitHub App installation needs the Pull requests: read permission.";
    case "backfilling":
      return `Reading the earlier pull requests over the next passes${since}.`;
    case "deferred":
      return `Reading the earlier pull requests waits for GitHub's rate limit${since}.`;
    default:
      return "";
  }
}

/** One line of a probe's checklist: its step, how it ended and what it found. */
export interface KnowledgeSourceCheckLine {
  name: string;
  outcome: "passed" | "refused" | "attention";
  detail: string;
}

/** Each checklist step as the dashboard names it; a step this build does not know keeps
 *  its own name. */
export const CHECK_STEPS: Record<string, string> = {
  credential: "Credential",
  permissions: "Permissions",
  repositories: "Repositories",
  private_repositories: "Private repositories",
  issues: "Issues",
  mode: "Mode",
};

/** Each outcome's status word, which the line's text holds beside its icon. */
export const CHECK_OUTCOMES: Record<KnowledgeSourceCheckLine["outcome"], string> = {
  passed: "Passed",
  refused: "Refused",
  attention: "Needs attention",
};

function checkLine(value: unknown): KnowledgeSourceCheckLine | null {
  if (typeof value !== "object" || value === null) return null;
  const { name, outcome, detail } = value as Record<string, unknown>;
  if (typeof name !== "string" || !(typeof outcome === "string" && Object.hasOwn(CHECK_OUTCOMES, outcome))) return null;
  return {
    name,
    outcome: outcome as KnowledgeSourceCheckLine["outcome"],
    detail: typeof detail === "string" ? detail : "",
  };
}

/** The checklist lines of a probe, or of a refused check or add (its `detail.checks`);
 *  null for anything else or a checklist with no line this build can read. */
export function checkLines(from: unknown): KnowledgeSourceCheckLine[] | null {
  const raw =
    from instanceof ApiError
      ? from.detail.checks
      : typeof from === "object" && from !== null
        ? (from as { checks?: unknown }).checks
        : undefined;
  if (!Array.isArray(raw)) return null;
  const lines = raw.map(checkLine).filter((l): l is KnowledgeSourceCheckLine => l !== null);
  return lines.length ? lines : null;
}

/** The private repositories a github probe found, by name. */
export function privateRepositories(probe: KnowledgeSourceProbe | null | undefined): string[] {
  return (probe?.repositories ?? []).filter((r) => r.private).map((r) => r.repository);
}

/** The statement a person gives for a github source's private repositories. */
export function privateRepositoriesLabel(names: readonly string[]): string {
  return `I confirm this namespace's readers are the intended audience of these private repositories: ${names.join(", ")}`;
}

/** The private repositories a refused github update names (`private_not_attested`); null
 *  for any other error. */
export function unattestedRepositories(e: unknown): string[] | null {
  if (!(e instanceof ApiError) || e.detail.reason !== "private_not_attested") return null;
  const named = e.detail.repositories;
  return Array.isArray(named) ? named.map(String) : [];
}

/** A recording source's option its credential cannot serve, and the first scope it
 *  lacks for it. */
export interface KnowledgeSourceMissingScope {
  feature: "meeting_transcripts" | "summaries";
  scope: string;
}

/** What transcribing a source's audio and video would take, as an add dry run and a check
 *  project it (`transcriptionLines` words it). */
export interface KnowledgeSourceTranscription {
  /** Null, with `window_days`, for a Drive source that transcribes each file once. */
  audio_hours_per_window: number | null;
  window_days: number | null;
  daily_quota_hours: number;
  fits: boolean;
  files_counted: number;
  /** The hours are an estimate: some lengths were estimated from file size, or a
   *  recording scope's count was scaled from the people read. */
  estimated: boolean;
  /** The hours are a floor: the count stopped short or left something out. */
  cut: boolean;
  backfill_hours: number;
  /** A recording source's backfill in days; null for a Drive source. */
  backfill_days: number | null;
  /** Null when the namespace's daily quota is 0. */
  backfill_days_at_quota: number | null;
  cost_usd_per_window: number | null;
  backfill_cost_usd: number | null;
  /** On route `remote`, a local transcriber takes some of the hours, which cost nothing:
   *  the costs price only the remote one's. Absent from an older server. */
  partly_local?: boolean;
  route: "local" | "remote" | "none" | "unpriced" | "unread";
  /** A recording source that keeps the store's own meeting transcripts: a counted meeting
   *  that has one is not transcribed. Absent from an older server. */
  meeting_transcripts?: boolean;
  /** Each media kind no file of which is transcribed, and why. Absent from an older
   *  server. */
  untranscribed?: KnowledgeSourceUntranscribed[];
}

/** A media kind a source includes no file of which is transcribed: no transcriber takes it
 *  (`no_route`), or a remote one with no price does (`unpriced`). */
export interface KnowledgeSourceUntranscribed {
  kind: "audio" | "video";
  reason: "no_route" | "unpriced";
}

export interface KnowledgeSourceAddResult {
  name: string;
  kind: string;
  namespace: string;
  config: Record<string, unknown>;
  probe: KnowledgeSourceProbe;
  dry_run: boolean;
  /** A dry run of a source with media; absent from an older server. */
  transcription?: KnowledgeSourceTranscription | null;
  /** A dry run of a source with media whose projection could not be read. */
  transcription_unread?: boolean;
  /** Who would read the source's copies; absent from an older server. */
  access_rule?: AccessRule | null;
  /** The request fields the server did not know: a build a release behind names `repo`. */
  ignored_args?: string[];
  /** A slack source: its channels, its days of earlier threads and the notice to post. */
  channels?: KnowledgeSourceChannel[];
  backfill_days?: number | null;
  notice?: string;
  /** A recording source's recording links as added; absent from an older server. */
  recording_links?: boolean;
  /** The added source's tier check (a dry run's, as the add would store it). */
  tier_check?: TierCheck | null;
  /** What the server chose for a field the add left out: the mining switch's default for
   *  the source's origin (`mining_origin`). Absent from an older server. */
  applied?: AppliedOption[];
  mining_origin?: string;
  /** What the add stored the source despite, a dry run's included; absent from an older
   *  server. */
  warnings?: KnowledgeSourceWarning[];
  /** A dry run's Who reads offers; null or absent where the credential mode or the
   *  source's options set who reads it, and from an older server. */
  paths?: PathOffer[] | null;
  /** With an offer, or a source, that needs the acknowledgement: what it exposes, the
   *  readers and the hash an add sends as `collection_wide_ack`. */
  exposure?: SourceExposure | null;
  reader_count?: number | null;
  ack_hash?: string;
}

/** A permission path a dry run offers: the `access` the add takes, whether picking it needs
 *  the acknowledgement, and the capability word the kind proved for it. */
export interface PathOffer {
  access: string;
  needs_ack: boolean;
  word?: string;
}

/** What a source exposes to every reader of its collection: its roots, the largest first,
 *  and the counts. A mail source's roots are its mailboxes (`kind` mailbox), each with
 *  the people its worker last listed as reading it (`members`, null before a complete
 *  listing) and its threads as `items`. */
export interface SourceExposure {
  roots: { id: string; title: string; kind: string; items?: number | null; members?: number | null }[];
  more_roots: number;
  other: number;
  counted: number;
  complete: boolean;
  narrower?: string;
  flagged?: string[];
}

export interface KnowledgeSourceCheckResult extends KnowledgeSourceProbe {
  name: string;
  reachable: boolean;
  summary: string;
  checked_at: string;
  /** A source with media; absent from an older server. */
  transcription?: KnowledgeSourceTranscription | null;
  /** A source with media whose projection could not be read. */
  transcription_unread?: boolean;
}

export interface KnowledgeSourceRotateResult {
  name: string;
  probe: KnowledgeSourceProbe;
  rotated_at: string;
}

/** What a call that changes a worker source says of its stored copies: `kept`,
 *  `retiring`, `expiring` (with the two times) or `none`; "" for any other source, and
 *  absent from an older server. `copiesWords` words it. */
export interface SourceCopies {
  copies?: string;
  /** With `expiring`: when the copies stop being served, and when they are deleted. */
  copies_withheld_at?: string;
  copies_delete_at?: string;
}

/** Why documents leave a source and who asked: an email address or a principal
 *  (`user:<id>`); "" for the signed-in person, whom the server records. */
export interface RemovalAsk {
  reason: RemovalReason;
  requester: string;
}

/** The reasons a removal records, as the server takes them (`removals.REASONS`). */
export const REMOVAL_REASONS = ["privacy", "legal", "quality", "other"] as const;
export type RemovalReason = (typeof REMOVAL_REASONS)[number];

/** The words of a removal's reason and requester, and of the refusal of a requester. */
export const REMOVAL_WORDS = {
  reason: "Reason",
  reasons: { privacy: "Privacy", legal: "Legal", quality: "Quality", other: "Other" },
  requester: "Requester",
  requesterHelp: (me: string) =>
    `Who asked: an email address or a user id (user:<id>). Leave it empty for ${me || "yourself"}.`,
  requesterInvalid: "The requester must be an email address or a user id (user:<id>).",
  forGood: "Remove its documents for good (cannot be restored)",
  forGoodBody: "Every copy of its documents is deleted, at once or over the next sync passes, and cannot be restored.",
} as const satisfies { reasons: Record<RemovalReason, string> } & Record<string, unknown>;

/** Whether a call was refused for its requester, which is neither an email address nor a
 *  principal. */
export function isRequesterInvalid(e: unknown): boolean {
  return e instanceof ApiError && e.detail.reason === "requester_invalid";
}

/** A retirement that removed the source's documents for good, by what the server answered:
 *  a mirrored source's count is withheld; what the request's bound left, the worker removes. */
export function removedForGoodMessage(name: string, out: KnowledgeSourceRemoveResult): string {
  if (out.documents_withheld) return `Retired ${name}; its copies are being removed for good`;
  const left = out.documents_pending;
  if (left === 0) return `Retired ${name}; its documents are removed for good`;
  return `Retired ${name}; ${left === 1 ? "1 document is" : `${left} documents are`} still being removed for good`;
}

/** A removal for good a server a release behind answered: it names `reason` and `requester`
 *  in `ignored_args` and retires the documents restorably, which a removal for good of the
 *  retired source takes once every server runs this release. */
export function notRemovedForGoodMessage(name: string): string {
  return (
    `Retired ${name}, but the server that answered is a release behind: its documents are retired restorably, ` +
    `not removed for good. Once the upgrade completes, remove them for good with ` +
    `loom knowledge source remove --name ${name} --confirm ${name} --delete-documents.`
  );
}

export interface KnowledgeSourceRemoveResult extends Pick<SourceCopies, "copies"> {
  name: string;
  /** Live documents the recorded delete request covers; 0 when they are kept. Null when
   *  `documents_withheld`. */
  documents_pending: number | null;
  /** Of the source's live documents, those a legal hold preserves: they stay until the
   *  hold is released. 0 without the delete request; absent from an older server. Null
   *  when `documents_withheld`. */
  documents_on_hold?: number | null;
  /** No count is answered: a removal for good of a mirrored source's documents, or a
   *  caller whose labels may hide a document of the namespace. */
  documents_withheld?: boolean;
  /** A removal for good: the change that records it. */
  change_id?: string;
  /** The request fields the server did not read: a server a release behind names `reason`
   *  and `requester` and retires the documents restorably. */
  ignored_args?: string[];
}

export interface KnowledgeSourceSyncNowResult extends Pick<SourceCopies, "copies"> {
  name: string;
  /** Whether this deployment runs the sync worker, and for a source worker's registration
   *  also keeps worker copies; always true for an assigned source. */
  enabled: boolean;
  /** The earliest time the source's turn starts, which it does within a minute of it; ""
   *  when the request waits for the sync worker's next pass. Absent from an older server. */
  starts_after?: string;
  /** The request fields the server that answered did not read: one a release behind
   *  names `accept_absent` here and records a plain full request, and `retry`, recording
   *  a plain request. */
  ignored_args?: string[];
  /** With `retry`: the items of each class asked for that get one more try. */
  requeued?: Partial<Record<FailureClass, number>> | null;
}

/** What `knowledge.source.update` answers a pause or a resume of a worker source. */
export interface KnowledgeSourcePauseResult extends SourceCopies {
  name: string;
}

export const SYNC_OFF = "Sync is off on this deployment: sources are stored and checked, but nothing pulls from them.";

/** When the turn a recorded sync request asked for starts. `worker`: the kind of a worker
 *  source. A worker subject syncs an assigned one, so its next check starts the turn; a
 *  source worker's registration is read again at its next turn in the sync worker's pass,
 *  which runs one only while the deployment also keeps worker copies. No time, or one
 *  that does not parse, is a request that waits for the sync worker's pass. */
export function syncRequestWords(
  out: Pick<KnowledgeSourceSyncNowResult, "enabled" | "starts_after">,
  worker: WorkerKind | null = null,
): string {
  if (!out.enabled && worker === "registered")
    return "Requested. Nothing runs until sync and stored worker copies are on for this deployment.";
  if (!out.enabled) return "Requested. Sync is off on this deployment: nothing runs until it is on.";
  if (worker === "assigned") return "Requested. Its worker starts it at its next check.";
  if (worker === "registered") return "Requested. It is read again at its next turn.";
  const at = parseChTime(out.starts_after);
  if (!at) return "Requested. It starts at the next scheduled pass.";
  return at.getTime() <= Date.now()
    ? "Sync starts within a minute"
    : `Sync starts at ${listTimeTitle(out.starts_after)}`;
}

/** What the copy calls the place a source lives on; a collection is never a namespace. */
export type PlaceNoun = "repository" | "namespace" | "collection";

/** A source's access rule in the dashboard's words. */
export interface AccessRuleWords {
  /** The server stated a policy this dashboard words: Add waits for one. */
  stated: boolean;
  /** Who reads the copies. */
  policy: string;
  /** One line per share of the provider's that the permission check does not follow. */
  limits: string[];
  /** How a token that is no person reads; "" unless the provider's permissions decide. */
  token: string;
  /** How long each copy's access list is trusted, and whether the deployment's cap cuts
   *  the source's own bound; "" unless the server answers a bound. */
  bound: string;
  /** When a copy is rechecked with the source before it is shown; "" with no recheck age. */
  recheck: string;
  /** Whether Loom keeps a copy; "" when the server does not say. */
  copy: string;
  /** Whether later matches are imported; "" when the server does not say. */
  later: string;
}

// Maps, so a code that happens to name an object member (`toString`) has no sentence.
const POLICY_WORDS = new Map<string, (noun: PlaceNoun) => string>([
  [
    "collection_wide",
    (noun) => `Everyone who can see this ${noun} can read the copies. The provider's permissions are not checked.`,
  ],
  [
    "source_permission_checked",
    (noun) =>
      `Someone reads a copy only if they can see this ${noun} and the provider's permissions, as Loom last listed them, also admit them.`,
  ],
  ["owner_only", (noun) => `Only the source's owner reads the copies, whoever can see this ${noun}.`],
  [
    "current_team_access",
    (noun) =>
      `The source's owner reads it, and each member of this ${noun} who links their own account reads it through that account.`,
  ],
  [
    "presenters_listed",
    (noun) =>
      `Someone reads a copy only if they can see this ${noun}, presented their own account to the source, and their account's last listing held the item.`,
  ],
]);

// The same rules in a list's few words: who reads the copies.
const POLICY_SHORT = new Map<string, string>([
  ["collection_wide", "Collection-wide"],
  ["source_permission_checked", "Per item"],
  ["owner_only", "Own account"],
  ["current_team_access", "Own account"],
  ["presenters_listed", "Observed"],
  ["unavailable", "Nobody for now"],
]);

/** Who reads a source's copies, in a list column's few words; "—" where the server states
 *  no rule, or one this dashboard does not know. A collection-wide source a person
 *  acknowledged names the readers it counted and when, or, while a public grant opens its
 *  collection, that grant in place of the count. */
export function readerPolicyShort(rule: AccessRule | null | undefined): string {
  const short = POLICY_SHORT.get(rule?.reader_policy ?? "") ?? "—";
  if (rule?.reader_policy !== "collection_wide") return short;
  const n = rule.reader_count;
  const at = typeof n === "number" ? rule.acknowledged_at : null;
  const readers = rule.public_grant ? "public grant" : at ? `${fmtInt(n ?? 0)} ${n === 1 ? "reader" : "readers"}` : "";
  return [short, readers, at ? `acknowledged ${listTimeTitle(at)}` : ""].filter(Boolean).join(" · ");
}

/** Whether `exposure` is a mail source's: its roots are mailboxes. */
export function namesMailboxes(exposure: SourceExposure | null): boolean {
  return exposure?.roots.some((r) => r.kind === "mailbox") ?? false;
}

/** A root as the Renew confirm names it: its title, and a mailbox's members when its worker
 *  listed them in full. */
function renewRoot(r: SourceExposure["roots"][number]): string {
  const name = r.title || r.id;
  if (r.kind !== "mailbox" || typeof r.members !== "number") return name;
  return `${name} (${fmtInt(r.members)} ${r.members === 1 ? "member" : "members"})`;
}

/** The source card's Renew confirm, and another confirm of an acknowledgement whose `act`
 *  stores it: what the source exposes (a mail source's mailboxes, with their members) and
 *  who reads it now. */
export function renewMessage(readers: number, exposure: SourceExposure | null, act = "Renewing"): string {
  const roots = (exposure?.roots.length ?? 0) + (exposure?.more_roots ?? 0);
  const named = exposure?.roots.slice(0, 5).map(renewRoot).join("; ");
  const [one, many] = namesMailboxes(exposure) ? ["mailbox", "mailboxes"] : ["root", "roots"];
  const noun = roots === 1 ? one : many;
  return [
    `Every reader of this source's collection reads its copies: ${fmtInt(readers)} ${readers === 1 ? "reader" : "readers"} now.`,
    roots ? `It exposes ${fmtInt(roots)} ${noun}${named ? `: ${named}` : ""}.` : "",
    `${act} records you as acknowledging it at this count.`,
  ]
    .filter(Boolean)
    .join(" ");
}

/** The reader policy each Who reads offer's `access` stores. */
export const PATH_POLICY: Readonly<Record<string, string>> = {
  mirrored: "source_permission_checked",
  namespace: "collection_wide",
  observed: "presenters_listed",
};

/** A Who reads offer in the Library column's word for its policy, so a radio and the column
 *  never name one path two ways; its `access` code for one this dashboard does not know. */
export function pathWord(offer: Pick<PathOffer, "access">): string {
  const policy = PATH_POLICY[offer.access];
  return (policy && POLICY_SHORT.get(policy)) || offer.access;
}

const UNAVAILABLE_WORDS = new Map([
  ["auth_off", "Nobody can read the copies while sign-in is off on this deployment."],
  [
    "mirrored_sources_off",
    "Nobody can read the copies: permission-checked sources are turned off on this deployment, or not ready on every server yet.",
  ],
  [
    "worker_copies_off",
    "Nobody can read this source: an operator of this deployment has stored copies of worker sources turned off.",
  ],
  ["worker_paused", "Nobody can read this source while it is paused."],
]);

const LIMIT_WORDS = new Map([
  ["groups_not_expanded", "A file shared only with a group is shown to no one through that group."],
  ["selected_groups_only", "Only the groups this source selects, and the groups inside them, count."],
  ["link_shares_not_read", "A file shared only by link is shown to no one through the link."],
  [
    "single_presenter_items_held",
    "An item only one presenter's account lists is kept only once that person opts in, and only they read it.",
  ],
  [
    "enumeration_incomplete",
    "A presenter's listing may not name every item their account opens, so an item leaves their list only once their account is refused it.",
  ],
]);

/** The policies under which the provider's permissions decide who reads a copy. */
const PERMISSION_POLICIES = ["source_permission_checked", "owner_only"];

/** The one place a rule's codes become sentences. It words only what the answer carries:
 *  no rule, `not_stated` and a code this dashboard does not know never read as a known rule.
 *  `worker`: the rule is a source worker's registration's, which selects exact resources,
 *  keeps a copy only in some modes and has no permission listing. */
export function accessRuleWords(rule: AccessRule | null | undefined, noun: PlaceNoun, worker = false): AccessRuleWords {
  if (!rule || rule.reader_policy === "not_stated")
    return {
      stated: false,
      policy: "This server does not say who can read the copies.",
      limits: [],
      token: "",
      bound: "",
      recheck: "",
      copy: "",
      later: "",
    };
  const code = rule.reader_policy;
  const known = POLICY_WORDS.get(code);
  // A live registration keeps no copy for the sentence to name.
  const liveOwner = worker && code === "owner_only" && rule.stores_copy === false;
  const policy = liveOwner
    ? `Only the source's owner reads it, whoever can see this ${noun}.`
    : known
      ? known(noun)
      : code === "unavailable"
        ? worker && rule.reason === "mirrored_sources_off"
          ? // The registration this reason stops is a live one, which keeps no copy.
            "Nobody can read this source: permission-checked sources, which a live read also needs, are turned off on this deployment or not ready on every server yet."
          : (UNAVAILABLE_WORDS.get(rule.reason ?? "") ?? "Nobody can read the copies on this deployment for now.")
        : "This server states a rule this dashboard does not know.";
  return {
    stated: known !== undefined || code === "unavailable",
    policy,
    // A set: two limits this dashboard does not know share one line.
    limits: [
      ...new Set(
        (rule.limits ?? []).map(
          (limit) => LIMIT_WORDS.get(limit) ?? "This server names a limit this dashboard does not know.",
        ),
      ),
    ],
    token:
      !worker && PERMISSION_POLICIES.includes(code)
        ? "An agent's or a service account's token reads as no person: it gets only what the provider shares with anyone."
        : "",
    bound: boundWords(rule),
    recheck: rule.recheck_after_s
      ? `A copy whose access list is older than ${intervalWords(rule.recheck_after_s)} is checked with the source before it is shown, and held back when the source does not answer.`
      : "",
    copy:
      rule.stores_copy === true
        ? "Loom keeps a copy of each document."
        : rule.stores_copy === false
          ? "Read from the provider when asked; no copy is kept."
          : "",
    later:
      rule.later_matches === true
        ? "Documents that match later are imported too."
        : rule.later_matches === false
          ? worker
            ? "Only the selected resources; nothing is added later."
            : "Only the files selected are imported."
          : "",
  };
}

/** How long a mirrored source's copies trust their access lists; "" without a bound. */
function boundWords(rule: AccessRule): string {
  const bound = rule.permission_lag_bound_s;
  if (!bound) return "";
  const trusted = `Each copy's access list is trusted for ${durationWords(bound)} after the worker read it`;
  return rule.capped
    ? `${trusted}: this deployment's cap. The source's own bound is longer and applies again once a platform admin raises the cap.`
    : `${trusted}.`;
}

/** Seconds as their largest whole unit: "5 minutes", "6 hours", "1 day". */
function intervalWords(seconds: number): string {
  const units = [
    [86_400, "day"],
    [3600, "hour"],
    [60, "minute"],
    [1, "second"],
  ] as const;
  const [size, unit] = units.find(([each]) => seconds % each === 0) ?? [1, "second"];
  const n = seconds / size;
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}

/** How a source worker's registration reads, beside its kind on the source's row: its
 *  mode, a refreshed selection's interval, and that a copy is stored when the access
 *  rule says one is kept. "" for any other source, a registration the server answered
 *  no block for, and a mode this dashboard does not know. */
export function workerModeWords(
  s: Pick<KnowledgeSource, "kind" | "worker" | "worker_subject" | "managed_by" | "access_rule">,
): string {
  if (!isWorkerSource(s) || isAssignedSource(s) || !s.worker) return "";
  const copy = s.access_rule?.stores_copy === true ? ", copy stored" : "";
  switch (s.worker.mode) {
    case "live":
      return "read live";
    case "snapshot":
      return `snapshot${copy}`;
    case "selected_refresh": {
      const every = s.worker.interval_seconds;
      return `refreshed${every ? ` every ${intervalWords(every)}` : ""}${copy}`;
    }
    default:
      return "";
  }
}

/** A source's Permissions row: a warning badge, "" for none, and its sentence. */
export interface EvidenceWords {
  badge: string;
  text: string;
}

/** Whether the read check holds a current listing of the provider's permissions for a
 *  source whose copies those permissions decide, in words; null for a source with no
 *  such state. The server answers a connected source's state to its owner alone, and
 *  that of a source no person owns (a shared credential or a crawl) to the place's
 *  administrators: anyone else, and an older server, get no row for it. A code this
 *  dashboard does not know reads as one that could not be read, never as current. */
export function evidenceWords(
  detail: Pick<
    KnowledgeSourceDetail,
    "credential_mode" | "access_rule" | "owned_by_caller" | "permission_evidence" | "sync"
  >,
): EvidenceWords | null {
  const policy = detail.access_rule?.reader_policy ?? "";
  const code = detail.permission_evidence ?? "";
  if (detail.credential_mode === "shared" || detail.credential_mode === "crawl") {
    if (policy !== "source_permission_checked" || code === "") return null;
    if (code === "fresh") return { badge: "", text: "Current." };
    // One sentence whether or not a first sync has ended: an administrator may be shown
    // no sync time to tell the two apart.
    if (code === "stale")
      return {
        badge: "Not current",
        text: "Nobody can read these copies now: no current listing of the provider's permissions vouches for them. A sync that completes its listing makes them current.",
      };
    return { badge: "", text: "Not known. Open the source again in a moment." };
  }
  if (detail.credential_mode !== "connected" || !PERMISSION_POLICIES.includes(policy)) return null;
  switch (code) {
    case "":
      return { badge: "", text: detail.owned_by_caller ? "Not stated for now." : "Shown to the source's owner." };
    case "fresh":
      return { badge: "", text: "Current." };
    case "stale":
      // No listing exists before the first sync ends: the source is new, not out of date.
      return detail.sync.last_synced_at
        ? {
            badge: "Not current",
            text: "Nobody can read these copies now: no current listing of the provider's permissions vouches for them. Sync now, on the source's row, starts one.",
          }
        : { badge: "", text: "Not listed yet. Nobody can read the copies until the first sync completes." };
    default:
      return { badge: "", text: "Could not be read. Open the source again in a moment." };
  }
}

/** Each kind by the store it reads, as the add form names it; a recording keeps its generic
 *  label, since stored ones may predate the Zoom-only provider. */
const KIND_LABEL: Record<string, string> = {
  ...PROVIDER_LABELS,
  github: "GitHub issues",
  recording: "meeting transcripts",
  slack: "Slack channels",
  mcp: "worker source",
};

export function kindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind;
}

/** A source item's type and filter fields, in the words the forms and lists use. */
export const ITEM_LABELS: Record<string, string> = {
  folder: "Folder",
  file: "File",
  shared_drive: "Shared drive",
  filter: "Files matching",
  page: "Page",
  database: "Database",
  project: "Project",
  team: "Team",
  workspace: "Whole workspace",
  exclude_data_source: "Excluded data source",
  exclude_creator: "Excluded creator",
  channel: "Channel",
  name_contains: "name contains",
  kinds: "file types",
  modified_after: "changed after",
  in: "in folder",
};

export function sourceConfigText(value: unknown): string {
  if (Array.isArray(value)) return value.join(", ");
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** A stored item as a label, retaining its id and filter values; a Drive filter's `kinds`
 *  as the add form's file type patterns. */
export function sourceItemText(item: Record<string, unknown>): string {
  const { type, recursive, pulls, ...rest } = item;
  const label = (key: string) => ITEM_LABELS[key] ?? key;
  const text = (key: string, value: unknown) =>
    key === "kinds" && Array.isArray(value) ? fileTypePatterns(value.map(String)) : sourceConfigText(value);
  const fields = Object.entries(rest).map(([key, value]) =>
    key === "id" ? sourceConfigText(value) : `${label(key)}: ${text(key, value)}`,
  );
  return [
    label(String(type)),
    ...fields,
    ...(recursive ? ["(with subfolders)"] : []),
    ...(pulls === true ? ["(with pull requests)"] : []),
  ].join(" ");
}

/** The credential field's label for a kind, in the add and rotate forms. */
const CREDENTIAL_LABEL: Record<string, string> = {
  gdrive: "Service account key (JSON; stored encrypted, never shown again)",
  github: "GitHub App credential (JSON: app_id, installation_id, private_key; stored encrypted, never shown again)",
  linear: "Read-only API key (stored encrypted, never shown again)",
  notion: "Integration token (stored encrypted, never shown again)",
  recording: "Read-only credential (JSON; stored encrypted, never shown again)",
  slack: "Bot token (xoxb-…; stored encrypted, never shown again)",
};

export function credentialLabel(kind: string): string {
  return CREDENTIAL_LABEL[kind] ?? "Credential (stored encrypted, never shown again)";
}

/** The rotate form's credential label: its one field takes a tracker source's either form. */
export function rotateCredentialLabel(kind: string): string {
  return kind === "linear"
    ? 'Read-only API key, or an app\'s {"client_id", "client_secret"} as JSON (stored encrypted, never shown again)'
    : credentialLabel(kind);
}

export type SyncTone = "ok" | "warn" | "danger" | "muted";

export interface SyncBadge {
  text: string;
  tone: SyncTone;
  /** The badge's tooltip: what the state means. */
  tip: string;
}

/** What stopped a turn short, by the server's `cut_reason`. */
const CUT_LINE: Record<string, string> = {
  documents: "Stopped at the per-pass document limit",
  time: "Stopped at the per-pass time limit",
  rate_limited: "Stopped by the source's rate limit",
  reader_bound: "Stopped at the reader's own limit before the end of the listing",
  absence_check: "Ran out of time before it checked which documents the listing no longer names",
};

/** What stopped the last turn short and when it goes on; "" when nothing did. A later
 *  server may send a word this dashboard does not know, which is shown as it is. A rate
 *  limit waits the end of its back-off: the upstream budget's pause (`paused_until`), or
 *  an assigned source's next turn (`next_due_at`). A cut absence check waits the source's
 *  interval (`next_due_at`), and that turn lists the source again from its start. A
 *  source cut any other way is due at once, and the server then answers the time of the
 *  list call as its `next_due_at`. So an assigned source goes on at its worker's next
 *  turn, and every other source at the next sync pass. */
export function cutLine(sync: KnowledgeSourceSync, credentialMode?: string): string {
  const word = sync.cut_reason;
  if (!word) return "";
  const what = CUT_LINE[word] ?? `Stopped early (${word})`;
  const nextRun = credentialMode === "worker" ? "its worker's next turn" : "the next sync pass";
  if (word === "absence_check")
    return `${what}; lists the source again at ${listTimeTitle(sync.next_due_at) || nextRun}.`;
  const next = word === "rate_limited" ? listTimeTitle(sync.paused_until || sync.next_due_at) : "";
  return `${what}; continues at ${next || nextRun}.`;
}

/** Why a source is `blocked`: for an assigned source the reason its worker subject
 *  reported, for another what Loom could not read, so the sync stops. */
export const BLOCKED_LINE: Record<string, string> = {
  server_off: "The connection was turned off for this agent.",
  mapping_changed:
    "The connection's tools changed or are no longer allowed: check the connection's tool policy, then approve the mapping again.",
  api_version_changed:
    "The upstream reports another API version than the mapping was reviewed for: mount the profile reviewed for the new version beside this one, qualify it, then assign the source its digest.",
  tool_not_allowed: "This connection is not allowed for this agent.",
  retention_unreadable:
    "Sync stopped: Loom couldn't read this source's retention settings, so it reads and deletes nothing.",
  exclusion_rules_unreadable:
    "Sync stopped: Loom couldn't read the exclusion rules, so it reads nothing that a rule might exclude.",
  holds_unreadable: "Sync stopped: Loom couldn't read this namespace's legal holds, so it deletes nothing.",
  suppression_unreadable:
    "Sync stopped: Loom couldn't read the words kept out after erasures, so it writes nothing that could bring them back.",
  optout_unreadable:
    "Sync stopped: Loom couldn't read the namespace's attribution opt-out list, so it writes no meeting that could name someone on it.",
  tier_mismatch:
    "Sync stopped: this source's environment tier does not match this deployment's. Set the tier, or have a namespace admin record an override reason.",
};

/** What an admin does about a blocked source: save its retention or its exclusion rules
 *  again, ask for a sync once the store reads, or set its tier in its details. A map, so a
 *  reason that names an object member has no action. */
export const BLOCKED_ACTION: ReadonlyMap<string, "retention" | "rules" | "sync" | "tier"> = new Map([
  ["retention_unreadable", "retention"],
  ["exclusion_rules_unreadable", "rules"],
  ["holds_unreadable", "sync"],
  ["suppression_unreadable", "sync"],
  ["optout_unreadable", "sync"],
  ["tier_mismatch", "tier"],
]);

/** The pending-deletion dialog's title and buttons, which no second "Cancel" sits beside. */
export const STOP_DELETION_TITLE = "Stop the pending deletion?";
export const STOP_DELETION = "Stop the deletion";
export const KEEP_PENDING = "Keep it";

/** The row's retention, "Retention 30 days"; "" for none. */
export function retentionLine(s: Pick<KnowledgeSource, "retention_days">): string {
  const days = s.retention_days ?? 0;
  return days > 0 ? `Retention ${days} ${days === 1 ? "day" : "days"}` : "";
}

const TYPE_NOUNS: Record<string, [string, string]> = {
  meeting_transcript: ["meeting transcript", "meeting transcripts"],
  slack_thread: ["Slack thread", "Slack threads"],
  slack_channel_day: ["Slack channel day", "Slack channel days"],
  other_document: ["document", "documents"],
};

/** An item type's noun for `n` of it: "meeting transcript", "Slack threads"; an unknown
 *  type reads as itself. */
export function typeNoun(type: string, n: number): string {
  const [one, many] = TYPE_NOUNS[type] ?? [type, type];
  return n === 1 ? one : many;
}

/** "214 meeting transcripts and 3 documents": the counts of `byType` above 0; `documents`
 *  documents when none is. */
export function typedCounts(byType: RetentionByType | null | undefined, documents = 0): string {
  const parts = Object.entries(byType ?? {})
    .filter(([, n]) => typeof n === "number" && n > 0)
    .map(([t, n]) => `${n} ${typeNoun(t, n as number)}`);
  if (!parts.length) return documentsWord(documents);
  return parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

/** What stopping a pending change keeps, as the dialog's body says it. */
export function stopDeletionBody(change: Pick<PendingChange, "cause" | "previous">): string {
  if (change.cause === "store_check") return "Deleting what Zoom deleted stays off, and nothing is deleted.";
  if (isRuleChange(change)) return "The rule is removed, and nothing is deleted.";
  const days = change.previous?.retention_days;
  const back = typeof days === "number" && days > 0 ? `${days} ${days === 1 ? "day" : "days"}` : "none";
  return `Retention goes back to ${back}, and nothing is deleted.`;
}

/** Whether a pending change is an exclusion rule's: `knowledge.source.set_rules` stops it,
 *  removing the rule. */
export function isRuleChange(change: Pick<PendingChange, "cause">): boolean {
  return change.cause === "rule" || change.cause.startsWith("rule:");
}

/** The kinds whose sync checks every listed item against retention before it is fetched,
 *  and `mcp`, whose worker's uploads pass the same check at the put, as the server's
 *  `source_controls.RETENTION_KINDS` says (tests/unit/test_source_retention_words.py keeps
 *  the two equal): the server refuses retention on another kind (`kind_not_ready`). */
export const RETENTION_KINDS: readonly string[] = ["recording", "gdrive", "notion", "linear", "slack", "github", "mcp"];

/** Each kind by its product's name, as the server's refusals name it. */
const PRODUCT_NAMES: Record<string, string> = {
  github: "GitHub",
  recording: "Zoom",
  slack: "Slack",
  gdrive: "Google Drive",
  notion: "Notion",
  linear: "Linear",
};

/** Why a kind takes no retention yet, in the server's `kind_not_ready` words; "" for a kind
 *  that takes it. */
export function retentionNotReady(kind: string): string {
  if (RETENTION_KINDS.includes(kind)) return "";
  return `This Loom version does not apply retention or exclusion rules to ${PRODUCT_NAMES[kind] ?? kind} sources yet.`;
}

/** Whether a source takes retention: one whose copies live in the namespace, added with a
 *  shared credential. The server refuses it on any other (`not_governable`). */
export function takesControls(s: Pick<KnowledgeSource, "kind" | "credential_mode" | "access">): boolean {
  return s.credential_mode === "shared" && s.access === "namespace" && !isWorkerSource(s);
}

/** Whether a source takes retention: one that takes every control, or one assigned to a
 *  worker whose copies live in the namespace, which takes retention and a first-run window
 *  but no exclusion rules (the server's `sources.retention_governed`). */
export function takesRetention(
  s: Pick<KnowledgeSource, "kind" | "credential_mode" | "access" | "worker_subject" | "managed_by">,
): boolean {
  return takesControls(s) || (isAssignedSource(s) && s.access === "namespace");
}

/** Whether a source takes an unfurl option, the mirror of the server's rule: one whose
 *  copies live in the namespace, or one assigned to a worker subject, whatever its access.
 *  A mirrored source Loom syncs, a connected source and a worker's registration take none. */
export function takesUnfurl(
  s: Pick<KnowledgeSource, "kind" | "credential_mode" | "access" | "worker_subject" | "managed_by">,
): boolean {
  return isAssignedSource(s) || takesControls(s);
}

/** The words of the unfurl row and its dialog. */
export const UNFURL_LABEL = "Unfurl links";
export const UNFURL_APPLIES = "Applies to each item the next time it changes; items already stored keep their quotes.";
export const UNFURL_UNREADABLE = "The unfurl setting cannot be read; nothing is unfurled. Save it again to replace it.";
export const UNFURL_PER_DOCUMENT =
  "Counts are kept per document for this source: each document shows the pages it quotes.";
export const UNFURL_SAVED = "Unfurl links saved";

const UNFURL_OUTCOME_WORDS: Readonly<Record<string, string>> = {
  fetched: "fetched",
  capability_url: "skipped (capability URL)",
  not_allowlisted: "not on the list",
  over_limit: "over the per-item limit",
  failed: "failed",
};

/** The unfurl row's text: the hosts and the limits in force, or why nothing is unfurled. */
export function unfurlLine(view: UnfurlView | null | undefined): string {
  if (!view) return "Off";
  if (!view.readable) return UNFURL_UNREADABLE;
  const hosts = view.hosts.join(", ");
  if (!view.active) return `Off (per-item limit 0): ${hosts}`;
  const links = view.per_item === 1 ? "1 link" : `${fmtInt(view.per_item)} links`;
  return `${hosts} · ${links} per item, ${fmtInt(view.timeout_s)} s, ${fmtInt(view.max_chars)} characters per page`;
}

/** The last sync turn's unfurled links, "Last sync: 4 fetched, 1 skipped (capability URL)";
 *  "" when the turn unfurled none. */
export function unfurlCountsLine(counts: Record<string, number> | undefined): string {
  const parts = Object.entries(UNFURL_OUTCOME_WORDS)
    .filter(([outcome]) => (counts?.[outcome] ?? 0) > 0)
    .map(([outcome, words]) => `${fmtInt(counts?.[outcome] ?? 0)} ${words}`);
  return parts.length ? `Last sync: ${parts.join(", ")}` : "";
}

/** The reason the row menu's Privacy and retention… gives on a source that takes none. */
export const NO_CONTROLS_REASON =
  "Retention and exclusion rules apply to a source whose copies live in this namespace.";

/** The dialog that sets a source's retention and recording links, by the menu item that opens it. */
export const PRIVACY_AND_RETENTION = "Privacy and retention…";

/** How long a source with no retention of its own keeps its documents, after "kept",
 *  by kind; the SDK's `loom sources show` prints the same (`cli_sources.KEPT_WHILE`, tests/unit/test_source_retention_words.py). */
export const KEPT_WHILE: Record<string, string> = {
  github: "while GitHub has them",
  recording: "until someone deletes them in Loom",
  gdrive: "while Drive has them",
  slack: "while Slack has them",
  notion: "while Notion has them",
  linear: "while Linear has them",
  mcp: "until its worker reports them gone",
};

/** What a recording source that deletes what Zoom deleted keeps, after "kept"; the SDK
 *  prints the same (`cli_sources.KEPT_WHILE_FOLLOWING`). */
export const KEPT_WHILE_FOLLOWING = "while Zoom has them";

/** A source's row and details with no retention: "No retention: kept while Drive has them". */
export function noRetentionLabel(kind: string, following = false): string {
  const kept = following && kind === "recording" ? KEPT_WHILE_FOLLOWING : KEPT_WHILE[kind];
  return kept ? `No retention: kept ${kept}` : "No retention";
}

/** Deleting what the store deleted, by kind: a recording source's switch and its helper,
 *  and the read-only line of a kind that always does. */
export const STORE_WORDS = {
  label: "Delete transcripts Zoom has deleted",
  help: "Zoom deletes cloud recordings after your account's retention period, and their owners delete them or move them to the trash. When this is on, Loom deletes its copy of a recording once Zoom says the recording is gone or marks its files deleted, with the decisions mined only from it. An answer that says neither keeps the copy.",
  checkNow: "Check Zoom now",
  checkAgain: "Check again",
  review: "Review and turn on…",
  turnOn: "Turn on",
  required: "Loom needs a finished Zoom check first.",
  stale: "The Zoom check is older than 7 days.",
  notApplied: "This server can't apply follow-the-store yet. Turn it on in Privacy and retention… after the upgrade.",
  heldSteps:
    "To remove them, turn off Delete transcripts Zoom has deleted, check Zoom, then turn it on again and confirm what the check found.",
  heldAction: `Open ${PRIVACY_AND_RETENTION}`,
} as const;

/** The copies (transcripts and summaries) of meetings Zoom deleted or trashed that Loom
 *  holds, more than it removes at once, as two lines: the count, then the three steps out of
 *  the hold. [] when none is held. */
export function storeHeldLines(held: number | null | undefined): string[] {
  if (!held) return [];
  const copies = held === 1 ? "1 copy" : `${count(held)} copies`;
  return [
    `Loom holds ${copies} of meetings Zoom deleted or trashed, more than it removes on its own: none was removed.`,
    STORE_WORDS.heldSteps,
  ];
}

/** The words of the follow-the-store fields, for a write an older server did not apply. */
export const STORE_FIELD_LABELS: Readonly<Record<string, string>> = {
  follow_store: STORE_WORDS.label,
  start_store_check: "the Zoom check",
};

/** The Zoom check a `start_store_check` write started. An older server answers without
 *  one, naming the field as ignored or not: a NotAppliedError, never a check. */
export function startedStoreCheck(out: {
  store_check?: StoreCheck | null;
  ignored_args?: string[] | null;
}): StoreCheck {
  const sent = ["start_store_check"];
  if (out.store_check && !notApplied(out, sent).length) return out.store_check;
  throw new NotAppliedError("knowledge.source.set_retention", sent, { labels: STORE_FIELD_LABELS });
}

/** The read-only line of a kind whose documents deleted at the store always go; "" for a
 *  recording source, which has a switch, and for a kind that names none. */
export function storeAlwaysLine(kind: string): string {
  if (kind === "slack") return "Messages deleted in Slack are removed from Loom. Always on.";
  if (kind === "gdrive" || kind === "notion" || kind === "linear" || kind === "github")
    return "Documents deleted at the store are removed from Loom. Always on.";
  return "";
}

/** "Dec 20, 2026", the date in UTC. */
export function utcDay(iso: string | null | undefined): string {
  const at = iso ? new Date(iso) : null;
  if (!at || Number.isNaN(at.getTime())) return "";
  return at.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
}

function count(n: number | null | undefined): string {
  return (n ?? 0).toLocaleString("en-US");
}

/** A Zoom check's counts in words: "Zoom no longer has 412 of 1,030 transcripts."; "" when
 *  the server withholds them. */
export function storeMissingLine(check: StoreCheck): string {
  if (check.missing_at_store === null || check.total === null) return "";
  return `Zoom no longer has ${count(check.missing_at_store)} of ${count(check.total)} transcripts.`;
}

/** A running Zoom check in words: "Checked 512 of 1,030.", or "Checking Zoom." when the
 *  server withholds the counts. */
export function storeProgressLine(check: StoreCheck): string {
  if (check.checked === null || check.total === null) return "Checking Zoom.";
  return `Checked ${count(check.checked)} of ${count(check.total)}.`;
}

/** The toast after deleting what Zoom deleted was turned on: the deletion it opened, or
 *  that it is on. */
export function storeFollowToast(name: string, change: PendingChange | null | undefined, changed: boolean): string {
  if (!change || !changed) return `${name} now deletes the transcripts Zoom has deleted.`;
  if (foundNothing(change))
    return `${name} starts deleting the transcripts Zoom has deleted ${momentAhead(change.deletes_at)}.`;
  const what =
    change.documents === null ? "The transcripts Zoom deleted" : `${count(change.documents)} transcripts Zoom deleted`;
  return `${what} will be deleted from ${name} in 1 hour.`;
}

/** A failed Zoom check in words, with why it stopped; without, where the server withholds
 *  its error from a caller whose labels may hide a transcript. */
function stoppedLine(check: StoreCheck): string {
  const why = check.error.replace(/\.$/, "");
  return why ? `Zoom check stopped: ${why}.` : "Zoom check stopped.";
}

/** Until when a done check turns deletion on, as a sentence; "" without the date. */
export function storeUsableLine(check: StoreCheck): string {
  const day = utcDay(check.usable_until);
  return day ? `You can turn on deletion from this check until ${day}.` : "";
}

/** The Privacy and retention… step before a check is done: what the check does, with why
 *  the last one is not usable. `held`: the transcripts Loom holds now. */
export function storeCheckIntro(check: StoreCheck | null | undefined, held: number): string[] {
  const lines: string[] = [];
  if (check?.state === "failed") lines.push(stoppedLine(check));
  if (check?.state === "stale") lines.push(STORE_WORDS.stale);
  const each = held > 0 ? `each of the ${count(held)} transcripts it holds` : "each transcript it holds";
  lines.push(
    `Loom first asks Zoom about ${each}. This changes nothing and takes up to 6 hours. You can close this dialog: the source row shows when the check is done.`,
  );
  return lines;
}

/** A source row's line of its Zoom check, for an admin, with the action it offers; null
 *  when no check ran, and for a source that deletes what Zoom deleted already, whose
 *  sweeps ask Zoom and which takes no check. */
export function storeCheckRowLine(
  check: StoreCheck | null | undefined,
  following: boolean,
): { text: string; action: "review" | "again" | null } | null {
  if (!check || following) return null;
  switch (check.state) {
    case "running":
      return {
        text:
          check.checked === null || check.total === null
            ? "Checking Zoom."
            : `Checking Zoom: ${count(check.checked)} of ${count(check.total)} transcripts.`,
        action: null,
      };
    case "done": {
      // Both are "" for an admin whose labels may hide a transcript: the check's counts and
      // its date are withheld.
      const parts = [storeMissingLine(check), storeUsableLine(check)].filter(Boolean);
      return {
        text: parts.length ? `Zoom check finished: ${parts.join(" ")}` : "Zoom check finished.",
        action: "review",
      };
    }
    case "failed":
      return { text: stoppedLine(check), action: "again" };
    case "stale":
      return { text: STORE_WORDS.stale, action: "again" };
    default:
      return null;
  }
}

/** What turning retention off keeps, as one sentence: "Documents are kept while Drive has
 *  them."; a recording source that deletes what Zoom deleted keeps them while Zoom has them. */
export function keptWithoutRetention(kind: string, following = false): string {
  const noun = kind === "recording" ? "Transcripts" : kind === "slack" ? "Threads" : "Documents";
  const kept = following && kind === "recording" ? KEPT_WHILE_FOLLOWING : KEPT_WHILE[kind];
  return `${noun} are kept ${kept ?? "until someone deletes them in Loom"}.`;
}

/** A source's retention scope as the dialog picks it: "" while none is picked. */
export type RetentionScope = "" | "discussions" | "all";

/** Whether a kind's retention scope is fixed to every document: it holds no meeting
 *  transcripts, and the server takes retention there only with `all` named. */
export function allDocumentsOnly(kind: string): boolean {
  return kind === "notion" || kind === "linear" || kind === "github";
}

/** The days field's words, around the number: "Delete meeting transcripts [30] days after
 *  the meeting". */
export function retentionSentence(kind: string, scope: RetentionScope): { lead: string; tail: string } {
  if (kind === "recording") return { lead: "Delete meeting transcripts", tail: "days after the meeting" };
  if (kind === "slack") return { lead: "Delete threads", tail: "days after their last message" };
  if (kind === "github") return { lead: "Delete issues", tail: "days after the issue's last change" };
  return {
    lead: kind === "gdrive" && scope !== "all" ? "Delete meeting transcripts" : "Delete documents",
    tail: "days after the document's last change",
  };
}

/** **Applies to** on a Drive source, and what each choice reaches. */
export const APPLIES_TO_OPTIONS = [
  { value: "discussions" as const, label: "Meeting transcripts only" },
  { value: "all" as const, label: "Every document in this source" },
];

/** Under **Applies to**: what "Every document" deletes besides transcripts; under the days
 *  field of a source that holds no transcripts, why it reaches every document. "" else. */
export function scopeNote(kind: string, scope: RetentionScope, days: number): string {
  if (allDocumentsOnly(kind))
    return "Every document. This source holds no meeting transcripts, so retention applies to every document.";
  if (kind === "gdrive" && scope === "all")
    return `Specs, runbooks and other files nobody has edited for ${plural(days, "day")} will be deleted too.`;
  return "";
}

/** "30 days after the meeting": a retention as Source details and the SDK's `loom sources
 *  show` print it (`cli_sources.retention_clause`); "" for none. */
export function retentionClause(days: number, scope: string, kind: string): string {
  if (days <= 0) return "";
  const span = plural(days, "day");
  if (kind === "recording") return `${span} after the meeting`;
  if (kind === "slack") return `${span} after the conversation`;
  if (kind === "github") return `${span} after the issue's last change`;
  if (scope === "discussions") return `${span} after each document's last change, for meeting transcripts`;
  return `${span} after each document's last change`;
}

/** The retention below the source's own that deletes its documents first, in words; "" when
 *  it is the source's own or none applies. */
export function effectiveRetentionLine(e: EffectiveRetention | null | undefined): string {
  if (!e || e.owner === "source" || e.days <= 0) return "";
  const who = e.owner === "org" ? "Your organization's retention" : "Namespace retention";
  return `${who} deletes documents ${plural(e.days, "day")} after they were added.`;
}

/** "214 meeting transcripts", or with several types "214 documents (200 meeting
 *  transcripts, 14 documents)". */
function countedTypes(byType: RetentionByType, documents: number): string {
  const parts = Object.entries(byType)
    .filter(([, n]) => typeof n === "number" && n > 0)
    .map(([t, n]) => `${n} ${typeNoun(t, n as number)}`);
  if (parts.length === 1) return parts[0];
  const total = documentsWord(documents);
  return parts.length ? `${total} (${parts.join(", ")})` : total;
}

/** What a retention preview deletes and keeps, a sentence for each count above 0. Never a
 *  clock time: the hour starts at the confirm, which comes later. */
export function previewSentences(
  w: WouldDelete,
  kind: string,
  scope: RetentionScope,
  days: number,
  /** The documents are what a Zoom check found Zoom deleted, not past retention. */
  deletedAtZoom = false,
): string[] {
  if (w.counts_withheld || w.documents === null || w.by_type === null) {
    const what = deletedAtZoom ? "Every transcript Zoom deleted" : `Everything older than ${plural(days, "day")}`;
    return [
      `${PREVIEW_COUNTS_WITHHELD} ${what}, including what you cannot read, will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.`,
    ];
  }
  const atLeast = w.decisions_exact ? "" : "at least ";
  const transcriptsOnly = Object.entries(w.by_type).every(([t, n]) => !n || t === "meeting_transcript");
  const lines: string[] = [];
  if (w.documents > 0) {
    const one = w.documents === 1;
    const what = countedTypes(w.by_type, w.documents);
    const decisions = w.decisions_deleted
      ? `${one ? "It" : "They"} and ${atLeast}${plural(w.decisions_deleted, "decision")} mined only from ${one ? "it" : "them"}`
      : one
        ? "It"
        : "They";
    const why = deletedAtZoom
      ? `${one ? "was" : "were"} deleted at Zoom`
      : `${one ? "is" : "are"} older than ${plural(days, "day")}`;
    lines.push(
      `${what} ${why}. ${decisions} will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.`,
    );
  }
  const decisionsKept = w.decisions_kept ?? 0;
  if (decisionsKept > 0) {
    const one = decisionsKept === 1;
    const kept = plural(decisionsKept, "decision");
    lines.push(
      `${w.decisions_exact ? kept : `At least ${kept}`} a person kept (pinned, confirmed, edited or with an outcome) ${one ? "stays, with its quotes" : "stay, with their quotes"} from these ${transcriptsOnly ? "transcripts" : "documents"}, and ${one ? "is" : "are"} marked 'Source gone'.`,
    );
  }
  const held = w.documents_on_hold ?? 0;
  if (held > 0) {
    const noun = kind === "recording" || scope === "discussions" ? "transcript" : "document";
    lines.push(
      `${plural(held, noun)} ${held === 1 ? "is" : "are"} on legal hold and will be deleted when the hold is released.`,
    );
  }
  const shortened = w.shortened ?? 0;
  if (shortened > 0) {
    const one = shortened === 1;
    // The line of deleted documents says how to stop the change; without one, this does.
    const stop = w.documents > 0 ? "" : " Until then, Cancel on the source's row stops it.";
    lines.push(
      `${plural(shortened, "thread")} ${one ? "keeps its" : "keep their"} newer messages. ${one ? "Its" : "Their"} messages older than ${plural(days, "day")} will be deleted 1 hour after you confirm, from every earlier version too, and cannot be restored.${stop}`,
    );
  }
  const heldThreads = w.shortened_on_hold ?? 0;
  if (heldThreads > 0) {
    lines.push(
      `${plural(heldThreads, "thread")} on legal hold ${heldThreads === 1 ? "loses its" : "lose their"} messages older than ${plural(days, "day")} when the hold is released.`,
    );
  }
  const undated = w.unknown_time ?? 0;
  if (undated > 0)
    lines.push(
      `${documentsWord(undated)} ${undated === 1 ? "has" : "have"} no date and ${undated === 1 ? "is" : "are"} kept.`,
    );
  return lines;
}

/** Why a preview gives no count (`counts_withheld`). */
export const PREVIEW_COUNTS_WITHHELD = "Your labels may hide documents of this namespace, so no count is shown.";

/** Why a source's document counts are not shown (its `counts_withheld`): its retention
 *  counts, and what a shared source's turns counted. */
export const SOURCE_COUNTS_WITHHELD =
  "Your labels may hide documents of this namespace, so this source's document counts are not shown.";

/** Whether a preview asks for the typed confirm: it deletes at least one document, or
 *  older messages of a chat thread, held ones included, or its counts are withheld, which
 *  the server confirms whatever it deletes. */
export function previewDeletes(w: WouldDelete): boolean {
  if (w.counts_withheld) return true;
  return (w.documents ?? 0) + (w.documents_on_hold ?? 0) + (w.shortened ?? 0) + (w.shortened_on_hold ?? 0) > 0;
}

/** A preview that deletes nothing now: "No meeting transcript is older than 30 days. They
 *  will be deleted as they pass 30 days." Without `would`, the server withheld the preview
 *  of a change that reaches nothing the retention in force keeps (a longer or narrower
 *  one), so the sentence says that rather than a count. */
export function quietSentence(kind: string, scope: RetentionScope, days: number, would = true): string {
  const noun =
    kind === "slack"
      ? "thread"
      : kind === "recording" || (kind === "gdrive" && scope !== "all")
        ? "meeting transcript"
        : "document";
  const span = plural(days, "day");
  if (!would)
    return `This change deletes no ${noun} the retention in force keeps. They will be deleted as they pass ${span}.`;
  return `No ${noun} is older than ${span}. They will be deleted as they pass ${span}.`;
}

type ChangeCounts = Pick<PendingChange, "cause" | "by_type" | "documents" | "deletes_at">;

/** What a pending change deletes: its documents by type, or, for a chat source's retention
 *  change that deletes none, the older messages of the threads it cuts (`threads`, when a
 *  preview counted them); what it reaches, by its cause, when the server withholds the
 *  counts. */
function changeCounts(change: ChangeCounts, kind: string, threads = 0): string {
  if (change.documents === null && change.by_type === null) return pendingWhat(change);
  if ((change.documents ?? 0) > 0 || change.cause !== "retention" || kind !== "slack") {
    return pendingWhat(change);
  }
  return `older messages of ${threads > 0 ? plural(threads, "thread") : "chat threads past retention"}`;
}

/** Whether a pending change counted no document when it was confirmed. In an org with
 *  labelled documents a change that may delete waits its hour whatever it found, so it
 *  is worded by when it takes effect, never as "0 documents will be deleted". */
export function foundNothing(change: Pick<PendingChange, "by_type" | "documents">): boolean {
  return change.documents === 0 && !Object.values(change.by_type ?? {}).some((n) => (n ?? 0) > 0);
}

/** What a pending change is, by its cause: "The retention change". */
function changeNoun(change: Pick<PendingChange, "cause">): string {
  if (change.cause === "store_check") return "Deleting what Zoom deleted";
  if (isRuleChange(change)) return "The rule";
  return "The retention change";
}

/** A pending change that found nothing, as a sentence: "The retention change takes effect
 *  at 14:00 UTC (in 58 min)." */
function takesEffect(change: Pick<PendingChange, "cause" | "deletes_at">): string {
  return `${changeNoun(change)} takes effect ${momentAhead(change.deletes_at)}.`;
}

/** What a pending change deletes, by type: "214 meeting transcripts"; what it reaches, by
 *  its cause, when the server withholds the counts or it found nothing when confirmed:
 *  "the documents past retention". */
export function pendingWhat(change: Pick<PendingChange, "cause" | "by_type" | "documents">): string {
  if ((change.documents === null && change.by_type === null) || foundNothing(change)) {
    if (change.cause === "store_check") return "the transcripts Zoom deleted";
    if (isRuleChange(change)) return "the stored items it matches";
    return "the documents past retention";
  }
  return typedCounts(change.by_type, change.documents ?? 0);
}

/** Whether a change that found nothing may still cut older messages from chat threads it
 *  does not count: a chat source's retention change. */
function slackCut(change: ChangeCounts, kind: string): boolean {
  return kind === "slack" && change.cause === "retention";
}

/** A retention change already waits: what it deletes, when, and what the person may do. */
export function waitingLine(change: ChangeCounts, kind: string): string {
  if (foundNothing(change) && !slackCut(change, kind))
    return `A change is pending: ${takesEffect(change).replace(/^\w/, (c) => c.toLowerCase())} Stop it, or wait until it applies.`;
  return `A deletion is pending: ${changeCounts(change, kind)} will be deleted ${momentAhead(change.deletes_at)}. Stop it, or wait until it applies.`;
}

/** The toast after a retention was saved: the days, and the deletion it opened, which the
 *  row's Cancel stops; `shortened`, the chat threads its preview said lose older messages. */
export function retentionSavedToast(
  days: number,
  change: PendingChange | null | undefined,
  kind: string,
  shortened = 0,
): string {
  const set = `Retention set to ${plural(days, "day")}.`;
  if (!change) return set;
  if (foundNothing(change) && shortened === 0 && kind !== "slack")
    return `${set} It takes effect ${momentAhead(change.deletes_at)}, and deletes what is older than ${plural(days, "day")} then. Until then, Cancel on the source's row stops it.`;
  return `${set} ${sentenceCase(changeCounts(change, kind, shortened))} will be deleted ${momentAhead(change.deletes_at)}. Until then, Cancel on the source's row stops it.`;
}

/** What retiring a source keeps of its retention when its documents stay: the retention
 *  ends, and each pending deletion is cancelled. */
export function retireRetentionLines(days: number, changes: readonly PendingChange[]): string[] {
  const lines = days > 0 ? ["Its retention ends with it: the documents you keep stay until someone deletes them."] : [];
  if (!changes.length) return lines;
  if (changes.some((c) => c.documents === null) || changes.every(foundNothing)) {
    lines.push("The pending deletion is cancelled; what it would delete stays with the documents you keep.");
    return lines;
  }
  const byType: Record<string, number> = {};
  let documents = 0;
  for (const c of changes) {
    documents += c.documents ?? 0;
    for (const [t, n] of Object.entries(c.by_type ?? {})) byType[t] = (byType[t] ?? 0) + (n ?? 0);
  }
  lines.push(
    `The pending deletion of ${typedCounts(byType, documents)} is cancelled; they stay with the documents you keep.`,
  );
  return lines;
}

/** Privacy and retention…'s words, by step. */
export const PRIVACY_WORDS = {
  title: "Privacy and retention",
  deleteAutomatically: "Delete automatically",
  appliesTo: "Applies to",
  unreadable:
    "Loom couldn't read this source's saved retention, so it has stopped reading and deleting. The values below are defaults, not what was saved. Set the retention you want and save.",
  changeUnreadable:
    "Loom couldn't read a pending change of this source. Cancel it to go on: nothing it would delete is deleted.",
  cancelUnreadable: "Cancel the unreadable change",
  stale: "The documents changed since this preview. Review the new counts and confirm again.",
  deleteAndSave: "Delete and save",
  turnOff: "Turn off",
  turnOnLinks: "Turn on links",
  adminOnly: "Only a namespace admin can change these.",
  retentionAdminOnly: "Only a namespace admin can change retention.",
  linksAdminOnly: "Only a namespace admin can change recording links.",
  applied: "This change has already been applied.",
  typeName: "Type the source's name to confirm.",
  holds: "Loom couldn't read this namespace's legal holds. Try again in a minute.",
  noUnreadable: "Loom found no unreadable change of this source.",
  linksUnsupported: "Not changed: the server that answered does not support recording links yet. Try again.",
} as const;

/** A Slack source's opt-out reaction, the last field of Privacy and retention…'s Exclusion
 *  rules section. */
export const OPTOUT_WORDS = {
  label: "Opt-out reaction (emoji name)",
  placeholder: "no_entry_sign",
  help: "A thread whose first message carries this reaction, and any unthreaded message that carries it, is not read, and is removed if Loom holds it. Needs the reactions:read scope.",
  save: "Save reaction",
  set: "Set reaction",
  cleared:
    "Loom stops removing threads for the reaction. Removals waiting on a legal hold are cancelled when the hold ends; removed threads come back at their channel's next read.",
  scope: "This token lacks reactions:read. Add the scope to the app, reinstall it, then rotate the credential.",
} as const;

/** A reaction as the server stores it (`slack.optout_name`): colons and spaces stripped,
 *  lower-cased; "" for none. */
export function optoutName(raw: string): string {
  return raw.replace(/^[ :]+|[ :]+$/g, "").toLowerCase();
}

/** The typed-name step's title: "Set :no_entry_sign: as the opt-out reaction?" */
export function optoutConfirmTitle(reaction: string): string {
  return `Set :${reaction}: as the opt-out reaction?`;
}

/** The typed-name step's body, with the documents the source holds as the server counted
 *  them, or no count where the server withholds it (null): Loom cannot count the threads
 *  with the reaction before it reads Slack. */
export function optoutConfirmBody(reaction: string, documents: number | null): string {
  const held =
    documents === null
      ? "Loom"
      : `This source holds ${documents.toLocaleString("en-US")} ${documents === 1 ? "document" : "documents"}; Loom`;
  return `Loom removes every stored thread whose first message carries :${reaction}:, and every unthreaded message that carries it, the next time it reads the channel (within a day). ${held} cannot count the ones with the reaction before it reads Slack.`;
}

/** The line above a notice a change rewrote: "The notice changed. Post the new text in
 *  #design and #eng:" */
export function noticeChangedLead(names: readonly string[]): string {
  const where = channelPhrase(names);
  return `The notice changed. Post the new text in ${where || "each channel"}:`;
}

/** The ok channels a slack source reads, by name, as a notice's lead names them: not a
 *  followed channel it does not read. */
export function okChannelNames(channels: readonly KnowledgeSourceChannel[] | undefined): string[] {
  return (channels ?? [])
    .filter((c) => (!c.status || c.status === "ok" || miningPending(c)) && (!c.follow || c.follow === "reading"))
    .map((c) => c.name || c.id);
}

/** A Slack source's opt-out row in Source details' Excluded list. */
export function optoutRow(reaction: string): string {
  return `Threads with the :${reaction}: reaction`;
}

/** What every reader of a Slack source is told of its opt-out reaction. */
export function optoutLine(reaction: string): string {
  return `To leave out your messages, add the :${reaction}: reaction to a message, or to the first message of its thread.`;
}

/** The button on the opt-out row: it opens Privacy and retention… at the reaction field. */
export const OPEN_THE_SETTING = "Open the setting";

/** The toast after turning retention off. */
export function retentionOffToast(name: string): string {
  return `Automatic deletion is off for ${name}.`;
}

/** What turning recording links on asks, after its title: the transcripts whose citations
 *  gain a link, as the server counted them. */
export function linksConfirmLine(transcripts: number): string {
  return `Citations of ${transcripts.toLocaleString("en-US")} ${transcripts === 1 ? "transcript" : "transcripts"} will carry a Zoom link that agents may paste.`;
}

/** The toast after recording links were turned on or off, as the SDK's `loom sources
 *  links` prints it. */
export function linksToast(name: string, on: boolean): string {
  return on
    ? `Recording links are on for ${name}. Citations gain each meeting's Zoom share link, without its passcode, over the next sync passes.`
    : `Recording links are off for ${name}. Citations stop carrying them now, and the next sync pass removes them from storage.`;
}

/** A pending change as Source details lists it: "214 meeting transcripts will be deleted
 *  at 14:00 UTC (in 58 min)." */
export function pendingChangeLine(change: ChangeCounts, kind: string): string {
  if (foundNothing(change) && !slackCut(change, kind)) return takesEffect(change);
  return `${sentenceCase(changeCounts(change, kind))} will be deleted ${momentAhead(change.deletes_at)}.`;
}

/** A source's retention as its row and its details state it, "" when the server answered
 *  none or a source takes none: the days, else what keeps its documents. Values Loom could
 *  not read are never shown as saved, and "No retention" is not said beside a pending
 *  deletion, which would say two things at once. */
export function retentionSummary(
  s: Pick<
    KnowledgeSource,
    | "kind"
    | "credential_mode"
    | "access"
    | "worker_subject"
    | "managed_by"
    | "retention_days"
    | "retention_scope"
    | "retention_unreadable"
    | "pending_changes"
    | "follow_store"
  >,
): string {
  if (s.retention_days === undefined || s.retention_unreadable || !takesRetention(s)) return "";
  const clause = retentionClause(s.retention_days, s.retention_scope ?? "", s.kind);
  if (clause) return `Retention: ${clause}`;
  return s.pending_changes?.length ? "" : noRetentionLabel(s.kind, s.follow_store === true);
}

/** The server's bound on a source's retention (`source_controls.MAX_RETENTION_DAYS`). */
export const MAX_RETENTION_DAYS = 36500;

/** The first-run window field of Privacy and retention… on a source assigned to a worker. */
export const WINDOW_WORDS = {
  label: "First run reads back (days)",
  help: "Empty reads every item on the first run; 0 reads only items from after the source was added. It deletes nothing already stored.",
} as const;

/** How far back an assigned source's first run reads, after "First run reads", as the
 *  SDK's `loom sources show` prints it (`cli_sources.window_words`): a number of days, none
 *  from before the source was added (0), or every item (null). */
export function windowWords(days: number | null | undefined): string {
  if (typeof days !== "number") return "every item";
  if (days === 0) return "only items from after the source was added";
  return `back ${plural(days, "day")}`;
}

/** The toast after a save that changed only an assigned source's first-run window. */
export function windowSavedToast(name: string, days: number | null | undefined): string {
  return `The first run of ${name} reads ${windowWords(days)}.`;
}

/** An assigned source's first-run window as Source details shows it; "" on any other
 *  source and while its retention is unread. */
export function windowLine(
  s: Pick<
    KnowledgeSource,
    "kind" | "access" | "worker_subject" | "managed_by" | "retention_days" | "retention_unreadable" | "backfill_days"
  >,
): string {
  if (!isAssignedSource(s) || s.access !== "namespace" || s.retention_days === undefined || s.retention_unreadable)
    return "";
  return `First run reads ${windowWords(s.backfill_days)}.`;
}

/** What keeps a typed window from being sent; "" for empty (every item) or a whole number
 *  from 0 to MAX_RETENTION_DAYS. */
export function windowDaysProblem(text: string): string {
  const t = text.trim();
  return t === "" || (/^[0-9]+$/.test(t) && Number(t) <= MAX_RETENTION_DAYS)
    ? ""
    : `First run: empty, or a whole number of days from 0 to ${MAX_RETENTION_DAYS.toLocaleString("en-US")}.`;
}

/** What keeps a typed day count from being sent; "" for a whole number from 1 to
 *  MAX_RETENTION_DAYS. */
export function retentionDaysProblem(text: string): string {
  const t = text.trim();
  const n = Number(t);
  return /^[0-9]+$/.test(t) && n >= 1 && n <= MAX_RETENTION_DAYS
    ? ""
    : `Retention: a whole number of days from 1 to ${MAX_RETENTION_DAYS.toLocaleString("en-US")}.`;
}

/** "1 day", "30 days". */
function plural(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

/** Why an assigned source's turn `failed`, by the reason its worker subject reported. A
 *  map, so a reason that happens to name an object member (`toString`) has no sentence. */
const FAILED_REASON = new Map([
  ["rate_limited", "The source limited how often Loom may ask."],
  ["upstream_unavailable", "The source did not answer."],
  ["timeout", "The source took too long to answer."],
  ["protocol", "The source answered in a form Loom could not read."],
  ["internal", "Loom failed while it synced."],
]);

/** The documents an assigned source's last turn left out, one line per cause: the source
 *  is at its document limit, or the model gateway refused their embedding call; none when
 *  it imported everything it listed. */
export function notImported(sync: KnowledgeSourceSync, maxDocuments = 0): string[] {
  const docs = (n: number) => `${documentsWord(n)} not imported`;
  const overCap = sync.unconverted_reasons.over_cap ?? 0;
  const overBudget = sync.unconverted_reasons.over_budget ?? 0;
  const lines: string[] = [];
  if (overCap) lines.push(`${docs(overCap)}: the source is at its limit${maxDocuments ? ` of ${maxDocuments}` : ""}.`);
  if (overBudget)
    lines.push(
      `${docs(overBudget)}: the model gateway refused ${overBudget === 1 ? "its" : "their"} embedding call for this namespace.`,
    );
  return lines;
}

/** "1 document" / "12 documents". */
function documentsWord(n: number): string {
  return `${n} ${n === 1 ? "document" : "documents"}`;
}

/** The badge of an assigned source whose last full listing dropped more copies than one
 *  turn may retire, and the label of that state in the source's details. */
export const RETIREMENT_HELD = "Retirement held";

/** The badge of an assigned source whose field profile changed after its copies were made
 *  (`sync.profile_changed`). */
export const PROFILE_CHANGED = "Field profile changed: rewriting at next full pass";

/** A partition of an assigned source whose absent documents were held. */
export interface HeldPartition {
  partition: string;
  absent: number;
  copies: number;
}

/** One line for each partition whose documents are held while a retirement is held: its
 *  name, or the pooled documents, and how many of its documents the listing no longer
 *  named. None for a source the share was judged on whole, and from an older server. */
export function heldPartitionLines(sync: Pick<KnowledgeSourceSync, "absent_held" | "held_partitions">): string[] {
  if (!((sync.absent_held ?? 0) > 0)) return [];
  return (sync.held_partitions ?? []).map(
    (p) =>
      `Held: ${p.partition ? `partition ${p.partition}` : "documents of small or no partitions"} (${p.absent} of ${p.copies} documents absent)`,
  );
}

/** The badge of a source that synced but whose sync counts the server withheld. */
export const SYNC_COUNTS_WITHHELD_BADGE = "Counts withheld";
/** Why: the caller's labels may hide a document of the namespace, or could not be read. */
export const SYNC_COUNTS_WITHHELD =
  "The last sync ended. Your labels may hide a document of this namespace, or could not be read, so this source's counts are not shown, nor whether it holds a retirement.";

/** Why, for a shared source, whose turn's note and cut are withheld with its counts. */
export const SHARED_SYNC_COUNTS_WITHHELD =
  "The last sync ended. Your labels may hide a document of this namespace, or could not be read, so what it counted, and any note it left, is not shown.";

/** Whether the server withheld what a source's turns counted from the caller: a source
 *  whose turns count every document of the namespace, a shared one's or one assigned with
 *  namespace access (`takesRetention`), whose entry says `counts_withheld`. Its turn counts
 *  and `absent_held` then read 0, which is no count. */
export function syncCountsWithheld(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "managed_by"> &
    Partial<Pick<KnowledgeSource, "access" | "credential_mode" | "counts_withheld">>,
): boolean {
  return (
    s.counts_withheld === true &&
    takesRetention({ ...s, access: s.access ?? "", credential_mode: s.credential_mode ?? "" })
  );
}

/** What an assigned source's row says while a retirement is held: how many documents its
 *  last full listing no longer named, of how many, that they stay searchable, and what
 *  releases them. "" when none is held, and for a server that sends no count. */
export function absentHeldLine(sync: Pick<KnowledgeSourceSync, "absent_held" | "copies">): string {
  const held = sync.absent_held ?? 0;
  if (!(held > 0)) return "";
  const copies = sync.copies ?? 0;
  const one = held === 1;
  const what = copies > 0 ? `${held} of ${copies} documents` : documentsWord(held);
  return one
    ? `${what} is no longer listed at the source. Loom kept it, because a listing that drops this many at once is not trusted. It stays searchable until a full sync lists it again or someone accepts the loss.`
    : `${what} are no longer listed at the source. Loom kept them, because a listing that drops this many at once is not trusted. They stay searchable until a full sync lists them again or someone accepts the loss.`;
}

/** The name a surface shows for a container of a source of `kind`: a Linear project by its
 *  id, which is all its turn reads, and any other container (a channel, a repository, a
 *  board) by its name. */
export function containerLabel(kind: string, name: string): string {
  return kind === "linear" ? `project ${name}` : name;
}

/** A source row's line naming the container past its freshness bound longest; "" when none
 *  is, and from an older server. */
export function laggingLine(s: { kind: string; sync: Pick<KnowledgeSourceSync, "lagging_container"> }): string {
  const name = s.sync.lagging_container ?? "";
  return name ? `Behind: ${containerLabel(s.kind, name)}` : "";
}

/** The words of a container's health; a word a later server sends is shown as it is. */
export const CONTAINER_HEALTH: Record<string, { text: string; state: "success" | "warning" | "danger" | "neutral" }> = {
  ok: { text: "OK", state: "success" },
  failing: { text: "Failing", state: "danger" },
  rate_limited: { text: "Rate limited", state: "warning" },
  no_access: { text: "No access", state: "danger" },
  stopped: { text: "Stopped", state: "neutral" },
};

/** A container's documents given up on (after three failed passes, or at once when refused
 *  or too large), with up to five ids; "" when none is. */
export function containerLine(c: Pick<KnowledgeSourceContainer, "failing_items" | "failing_item_ids">): string {
  if (!(c.failing_items > 0)) return "";
  const ids = c.failing_item_ids.join(", ");
  const more = c.failing_items > c.failing_item_ids.length ? ", …" : "";
  return `${fmtInt(c.failing_items)} given up: ${ids}${more}`;
}

/** What a source's last revalidation pass did, and when its walk over every copy started or
 *  the last one ended; "" before its first pass. A copy whose retirement waits on the legal
 *  holds (one covers it, or they could not be read) is still live, so it is counted apart,
 *  and only when there is one. A pass stopped while it read copies again retires none of
 *  them, and one stopped while retiring leaves the rest to the next pass, so a partial pass
 *  that retired and deferred nothing says so. A failed pass names what it retired or
 *  deferred before the failure. */
export function revalidatedLine(r: KnowledgeSourceRevalidation | null | undefined): string {
  if (!r?.last_pass) return "";
  const when = r.rotation_started_at
    ? ` (rotation started ${relativeTime(r.rotation_started_at)})`
    : r.previous_rotation_ended_at
      ? ` (last rotation ended ${relativeTime(r.previous_rotation_ended_at)})`
      : "";
  const applied = r.last_retired + r.last_moved + r.last_held > 0;
  const held = r.last_held ? `, ${fmtInt(r.last_held)} deferred until legal holds allow retirement` : "";
  const counts = `${fmtInt(r.last_retired)} retired, ${fmtInt(r.last_moved)} moved${held}`;
  if (r.last_pass === "error") {
    return `The last recheck failed${applied ? ` after ${counts}` : ""}; the next sync pass tries again${when}`;
  }
  const n = r.last_checked;
  const line = `Rechecked ${fmtInt(n)} ${n === 1 ? "copy" : "copies"}: ${counts}${when}`;
  if (r.last_pass !== "partial") return line;
  return `${line}; last pass partial${applied ? "" : ": nothing retired"}`;
}

/** Under a containers table that lists fewer than the source has; "" when it lists all. */
export function containersShownLine(shown: number, total: number): string {
  return total > shown ? `Showing ${fmtInt(shown)} of ${fmtInt(total)} containers; failing and behind first` : "";
}

/** What an assigned source's row says while its copies are gone because nobody verified
 *  its connection within the deployment's bound: from their removal until a turn ends
 *  after it. The list carries no bound, so the line counts how long the connection went
 *  unverified, from the source's creation when it never was; "" otherwise. */
export function copiesExpired(sync: KnowledgeSourceSync, createdAt: string): string {
  const expired = parseChTime(sync.copies_expired_at);
  if (!expired) return "";
  const synced = parseChTime(sync.last_synced_at);
  if (synced && synced > expired) return "";
  const since = parseChTime(sync.verified_at) ?? parseChTime(createdAt);
  const hours = since ? Math.floor((expired.getTime() - since.getTime()) / 3_600_000) : 0;
  const days = Math.floor(hours / 24);
  const unchecked = days >= 2 ? `${days} days` : hours >= 1 ? `${hours} ${hours === 1 ? "hour" : "hours"}` : "too long";
  return `Copies removed: the connection was not checked for ${unchecked}. They are imported again at the next sync.`;
}

/** What an assigned source's row says while its copies are withheld and their deletion
 *  is still ahead: how many, since when nobody verified the connection (from the
 *  source's creation when nobody ever did), and when they are deleted. "" before the
 *  withhold time, after the deletion time, when the source holds no copy, and for a
 *  server that sends no times. The count is the server's; a server time is compared with
 *  this browser's clock, so a count may be absent, and the line then names none. */
export function copiesWithheld(sync: KnowledgeSourceSync, createdAt: string, now: number = Date.now()): string {
  const withheldAt = parseChTime(sync.copies_withheld_at);
  const deleteAt = parseChTime(sync.copies_delete_at);
  if (!withheldAt || !deleteAt || withheldAt.getTime() >= now || deleteAt.getTime() < now) return "";
  const copies = sync.copies_withheld;
  if (copies === 0) return "";
  const withheld = copies == null ? "Copies withheld" : `${copies} ${copies === 1 ? "copy" : "copies"} withheld`;
  const since = listTimeTitle(sync.verified_at) || listTimeTitle(createdAt);
  const deleted = listTimeTitle(sync.copies_delete_at);
  return `${withheld}: not verified since ${since}. Deleted on ${deleted} unless the worker verifies them.`;
}

/** A measured gap between two turns as one whole figure, rounded to the nearest: minutes
 *  (at least 1) below an hour, hours below two days, days from there. The unit follows
 *  the rounded figure, so 3,570 seconds read "1 hour", never "60 minutes". */
function gapWords(seconds: number): string {
  const count = (n: number, unit: string) => `${n} ${unit}${n === 1 ? "" : "s"}`;
  const minutes = Math.max(Math.round(seconds / 60), 1);
  if (minutes < 60) return count(minutes, "minute");
  const hours = Math.round(seconds / 3600);
  return hours < 48 ? count(hours, "hour") : count(Math.round(seconds / 86_400), "day");
}

/** What an assigned source's row says when its turns arrive less often than a copy bound,
 *  with the gap between its turns when the server measured one; "" when they do not, and
 *  for a word this build does not know. */
export function outsideBound(sync: Pick<KnowledgeSourceSync, "outside_bound" | "verified_gap_seconds">): string {
  const then = sync.outside_bound === "withhold" ? "withheld" : sync.outside_bound === "delete" ? "deleted" : "";
  if (!then) return "";
  const gap = sync.verified_gap_seconds ?? 0;
  const turns = gap > 0 ? `Turns arrive about every ${gapWords(gap)}, less often` : "Turns arrive less often";
  return `${turns} than the bound: its copies will be ${then} between turns.`;
}

/** The dependencies a held sync waits for, as the badge names them. */
export const DEPENDENCY_WORDS: Record<string, string> = {
  embedder: "the embedding model",
  extractor: "file reading",
  store: "Loom's database",
  upstream: "the upstream service",
};

/** The last sync as one badge. A turn that ended `ok` with a `cut_reason` reads
 *  "Incomplete", with what stopped it and when it goes on (`cutLine`); one with an
 *  `error` and no reason left a note and reads "Synced with a note", whatever the text
 *  says; one that left neither and holds a retirement reads "Retirement held", with
 *  `absentHeldLine` as its tip, where it would read "Synced". An
 *  assigned source's status says who acts next: nobody (`importing`, `failed`), or a
 *  person where the account was connected or the source was assigned. Its failed turn
 *  says why it failed, by its `reason`, and when it is retried. `withheld` is an
 *  assigned source's `copiesWithheld` line: over a status that waits for nobody (`ok`,
 *  `importing`, never run) the badge says the copies are withheld; a status that names
 *  its own remedy keeps its badge. A source blocked for its environment tier has its
 *  `tierCheck`'s line as the tip, which names both tiers. `now` is the time a pause or a
 *  deletion is compared against. */
export function syncBadge(
  sync: KnowledgeSourceSync,
  credentialMode?: string,
  maxDocuments = 0,
  withheld = "",
  {
    now = Date.now(),
    tierCheck = null,
    countsWithheld = false,
  }: { now?: number; tierCheck?: TierCheck | null; countsWithheld?: boolean } = {},
): SyncBadge {
  if (withheld && ["", "ok", "importing"].includes(sync.status))
    return { text: "Copies withheld", tone: "warn", tip: withheld };
  const cut = cutLine(sync, credentialMode);
  switch (sync.status) {
    case "":
      // A source a passing check released from a turned-off API has synced before.
      return sync.last_synced_at
        ? { text: "Sync requested", tone: "muted", tip: "The next sync writes the source's state." }
        : { text: "Never synced", tone: "muted", tip: "Loom has not synced this source yet." };
    case "upstream_disabled":
      return {
        text: "Upstream API turned off",
        tone: "danger",
        tip: sync.disabled?.action || "An admin of the upstream account must turn the API back on.",
      };
    case "importing":
      return { text: "Importing", tone: "muted", tip: cut || "First import in progress." };
    case "needs_reconnect":
      return { text: "Needs reconnecting", tone: "warn", tip: "Reconnect the account where it was connected." };
    case "blocked":
      return {
        text: "Blocked",
        tone: "warn",
        tip:
          (sync.reason === "tier_mismatch" && tierLine(tierCheck)) ||
          (BLOCKED_LINE[sync.reason ?? ""] ?? `Not synced. Reason: ${sync.reason || "not given"}.`),
      };
    case "revoked":
      return { text: "Access withdrawn", tone: "danger", tip: "Access was withdrawn at the provider." };
    case "ok": {
      const limits = notImported(sync, maxDocuments);
      if (limits.length) return { text: "Synced with a note", tone: "warn", tip: limits.join(" ") };
      if (cut) return { text: "Incomplete", tone: "warn", tip: cut };
      if (sync.error) return { text: "Synced with a note", tone: "warn", tip: `The last sync noted: ${sync.error}.` };
      // The server withheld the turn's counts (`syncCountsWithheld`): its 0 held is no
      // count, and a held retirement may keep copies in search. A shared source holds no
      // retirement, and the note or cut its turn left is withheld with its counts.
      if (countsWithheld) {
        const tip = credentialMode === "shared" ? SHARED_SYNC_COUNTS_WITHHELD : SYNC_COUNTS_WITHHELD;
        return { text: SYNC_COUNTS_WITHHELD_BADGE, tone: "muted", tip };
      }
      // The turn ended ok and wrote no error, and copies of documents the source no
      // longer lists stay in search: the row must not read "Synced".
      const held = absentHeldLine(sync);
      if (held) return { text: RETIREMENT_HELD, tone: "warn", tip: held };
      return { text: "Synced", tone: "ok", tip: "The last sync read every changed document." };
    }
    case "provider_removed":
      return {
        text: "Meet sync retired",
        tone: "warn",
        tip: "Add a Google Drive source for Meet transcripts and notes. Existing documents stay unless you ask to delete them.",
      };
    case "rate_limited": {
      // A future end of the upstream budget's pause, or an assigned source's next turn, is
      // the time the next request goes out; a past or empty one waits for the next pass.
      const ahead = (at: string | undefined) => {
        const due = parseChTime(at);
        return !!due && due.getTime() > now ? at : "";
      };
      return {
        text: "Rate limited",
        tone: "warn",
        tip: cutLine({
          ...sync,
          cut_reason: "rate_limited",
          paused_until: ahead(sync.paused_until),
          next_due_at: ahead(sync.next_due_at),
        }),
      };
    }
    case "dependency_hold": {
      const hold = sync.dependency_hold;
      const next = listTimeTitle(hold?.until);
      return {
        text: `Waiting for ${DEPENDENCY_WORDS[hold?.dependency ?? ""] ?? "a dependency"}`,
        tone: "warn",
        tip: `Nothing is charged to the items; the next try is ${next ? `at ${next}` : "at the next pass"}.`,
      };
    }
    case "upstream_budget_unavailable":
      return {
        text: "Waiting to sync",
        tone: "warn",
        tip: "Loom could not check the upstream's rate limit, so it sent nothing; the next pass tries again.",
      };
    case "credential_unavailable":
      return {
        text: "Waiting to sync",
        tone: "warn",
        tip: "The deployment's key manager has not answered, so Loom could not open the source's credential and read nothing; the next pass tries again.",
      };
    case "credential_revoked": {
      // Both times come with the status: the deletion date is derived from the first.
      const since = listTimeTitle(sync.revoked_since);
      const purge = listTimeTitle(sync.revoked_purge_at);
      const due = parseChTime(sync.revoked_purge_at);
      // Once the time has passed a rotation no longer saves the copies: it lets Loom read again.
      // Only a Slack source answers a deletion time; a rolling Drive source's copies are
      // deleted within the revocation purge's bound of the first refusal.
      const tip = !(since && purge)
        ? since
          ? `The upstream has refused this source's credential since ${since}. Loom deletes the source's copies; rotate it to read the source again.`
          : "The upstream revoked this source's credential. Loom deletes the source's copies; rotate it to read the source again."
        : due && due.getTime() <= now
          ? `Slack revoked this source's token on ${since}. Loom has been deleting the source's copies since ${purge}; rotate it to read the source again.`
          : `Slack revoked this source's token on ${since}. Rotate it before ${purge}, or Loom deletes the source's copies then.`;
      return { text: "Credential revoked", tone: "danger", tip };
    }
    case "credential_invalid":
      return {
        text: "Credential refused",
        tone: "danger",
        tip:
          credentialMode === "connected"
            ? "Your account connection stopped working. Reconnecting replaces it and retires the sources that use it, this one included, with their imported copies: add them again afterwards."
            : credentialMode === "crawl"
              ? "The delegated access was refused. Check the source and its delegation; a key that no longer works is replaced with knowledge.source.rotate."
              : "The stored credential no longer works: rotate it.",
      };
    case "too_many_users":
      // A source shown only by its codes (only attendees read its copies) has no error.
      return {
        text: "Account over the user limit",
        tone: "danger",
        tip:
          sync.error ||
          "The meeting store account has more active users than a source may read, so nothing is read: ask a platform admin to raise the limit, or name the people the source reads.",
      };
    case "failed":
      // An assigned source's failure carries its reason, and its worker subject retries
      // it. A reason of a later server is shown as it was sent.
      if (sync.reason) {
        const next = listTimeTitle(sync.next_due_at);
        const why = FAILED_REASON.get(sync.reason) ?? `The sync failed (${sync.reason}).`;
        return {
          text: "Sync failed",
          tone: "danger",
          tip: `${why} Retried by itself${next ? `, next at ${next}` : ""}.`,
        };
      }
      return {
        text: "Sync failed",
        tone: "danger",
        tip: sync.error ? `The last sync failed: ${sync.error}.` : "The last sync failed.",
      };
    default:
      return { text: sync.status, tone: "warn", tip: sync.error || sync.status };
  }
}

/** A sync block no turn has written: what `statusBadge` fills in around a status. */
export const BLANK_SYNC: KnowledgeSourceSync = {
  requested_at: "",
  last_synced_at: "",
  status: "",
  documents_seen: 0,
  changed: 0,
  removed: 0,
  unconverted: 0,
  unconverted_reasons: {},
  skipped: 0,
  error: "",
};

/** `syncBadge` for a caller that holds a status and a few of the block's fields, not a
 *  whole sync block. */
export function statusBadge(status: string, extra: Partial<KnowledgeSourceSync> = {}): SyncBadge {
  return syncBadge({ ...BLANK_SYNC, ...extra, status });
}

/** The statuses whose badge tip says what to do or when the next try is: a row shows the
 *  tip in place of the raw error, which is a code or the upstream's words. */
export const TIP_LINE_STATUSES: ReadonlySet<string> = new Set([
  "upstream_disabled",
  "dependency_hold",
  "upstream_budget_unavailable",
]);

/** "40 documents listed · 3 written · 1 retired · 2 not converted · 1 skipped · 2 held by a
 *  suite"; "" before a first turn. The source's details list the held files. */
export function syncCounts(sync: KnowledgeSourceSync): string {
  if (!sync.status) return "";
  const parts = [`${sync.documents_seen} ${sync.documents_seen === 1 ? "document" : "documents"} listed`];
  parts.push(`${sync.changed} written`);
  if (sync.removed) parts.push(`${sync.removed} retired`);
  if (sync.unconverted) parts.push(`${sync.unconverted} not converted`);
  if (sync.pending_transcription) parts.push(`${sync.pending_transcription} waiting for transcription`);
  if (sync.skipped) parts.push(`${sync.skipped} skipped`);
  if (sync.checks_held_total) parts.push(`${sync.checks_held_total} held by a suite`);
  if (sync.secrets_masked)
    parts.push(`${sync.secrets_masked} ${sync.secrets_masked === 1 ? "secret" : "secrets"} masked`);
  if (sync.secrets_held) parts.push(`${sync.secrets_held} ${sync.secrets_held === 1 ? "secret" : "secrets"} held`);
  if (sync.documents_refused) parts.push(`${sync.documents_refused} refused for a secret`);
  return parts.join(" · ");
}

const REASON_LABEL: Record<string, string> = {
  no_address: "no https link",
  no_extractor: "no extractor or transcriber for this file type",
  too_large: "over the size limit",
  extractor_unavailable: "file reading unavailable",
  "write_refused:CHECKS_REQUIRED": "held by a required suite",
  profile_refused: "refused by the field profile",
  no_transcript: "no transcript yet",
  transcript_off_host: "transcript link off the meeting store",
  participants_unreadable: "participants not readable",
  too_many_users: "account over the user limit",
  object_missing: "object missing from its bucket",
  object_mismatch: "object differs from its row",
  object_refused: "object refused by its bucket",
  object_outside: "object outside the profile's buckets",
  extraction_failed: "file could not be read",
};

/** A short label for each code an audio or video job of a source ends with (the server's
 *  `media.CODE_TEXT`, its bound codes and the run's own ends), which a source's turn records
 *  as `transcription_failed:<code>`. */
export const MEDIA_CODE_LABEL: Record<string, string> = {
  no_extractor: "no transcriber",
  stt_unpriced: "transcriber unpriced",
  too_large: "over the size limit",
  too_long: "too long",
  retries_exhausted: "failed on every attempt",
  cancelled: "cancelled",
  no_speech: "no speech",
  corrupt: "cannot be decoded",
  format_mismatch: "not the format it was sent as",
  unsupported_format: "codec not supported",
  resource_limit: "over the transcriber's limits",
  invalid_artifact: "transcript failed its check",
  original_gone: "original gone",
  transcript_gone: "transcript gone",
  source_gone: "gone at the source",
  source_changed: "changed at the source",
  credential_invalid: "store refused the credential",
  unsupported_source: "not read by every server yet",
  write_refused: "copy refused",
  checks_required: "held by a required suite",
  superseded: "a store transcript came first",
  internal: "unexpected error",
};

/** The prefix of a source's reason for a media item whose transcription failed. */
export const TRANSCRIPTION_FAILED = "transcription_failed:";

/** The reasons a recording source's turns record, each worded by `unconvertedDetail`. */
export const RECORDING_REASONS: readonly string[] = [
  "no_address",
  "no_transcript",
  "transcript_off_host",
  "participants_unreadable",
  "too_many_users",
  "no_extractor",
  ...Object.keys(MEDIA_CODE_LABEL).map((code) => `${TRANSCRIPTION_FAILED}${code}`),
];

/** The reasons a turn over a manifest of bucket objects records for a row its object
 *  kept out, each worded by `unconvertedDetail`. */
export const OBJECT_REASONS: readonly string[] = [
  "object_missing",
  "object_mismatch",
  "object_refused",
  "object_outside",
];

/** How many rows of a manifest of bucket objects their object kept out: missing from its
 *  bucket, different from its row, refused by its bucket or outside the profile's
 *  buckets. */
export function failedObjects(reasons: Record<string, number> | null | undefined): number {
  return OBJECT_REASONS.reduce((total, reason) => total + (reasons?.[reason] ?? 0), 0);
}

/** "Objects: 3 audio, 1 video, 12 documents": the rows of a manifest of bucket objects the
 *  last turn handled, without a type it handled none of; "" with none. */
export function objectCounts(
  sync: Pick<KnowledgeSourceSync, "objects_audio" | "objects_video" | "objects_document">,
): string {
  const parts: string[] = [];
  if (sync.objects_audio) parts.push(`${sync.objects_audio} audio`);
  if (sync.objects_video) parts.push(`${sync.objects_video} video`);
  if (sync.objects_document)
    parts.push(`${sync.objects_document} ${sync.objects_document === 1 ? "document" : "documents"}`);
  return parts.length ? `Objects: ${parts.join(", ")}` : "";
}

/** A reason in words: its label, "transcription failed (too long)" for a failed media
 *  item, else the reason as the server wrote it. */
function reasonLabel(reason: string): string {
  if (reason in REASON_LABEL) return REASON_LABEL[reason];
  if (!reason.startsWith(TRANSCRIPTION_FAILED)) return reason;
  return `transcription failed (${mediaCodeLabel(reason)})`;
}

/** The label of a failed media item's reason's code ("too long"), or the code itself. */
function mediaCodeLabel(reason: string): string {
  const code = reason.slice(TRANSCRIPTION_FAILED.length);
  return MEDIA_CODE_LABEL[code] ?? code;
}

/** Why documents were not converted, most first: "no extractor or transcriber for this
 *  file type: 2; http_404: 1". A reason the card has no words for is shown as the server
 *  wrote it. */
export function unconvertedDetail(reasons: Record<string, number>): string {
  return Object.entries(reasons)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .map(([reason, n]) => `${reasonLabel(reason)}: ${n}`)
    .join("; ");
}

/** A mirrored source's `transcription_codes` as lines without numbers, since a mirror's
 *  figures stay in it: "Some meetings wait for transcription" ("Some files" for Drive),
 *  then each reason media went untranscribed ("Not transcribed: no speech"). */
export function transcriptionCodeLines(kind: string, codes: readonly string[] | null | undefined): string[] {
  const lines: string[] = [];
  for (const code of codes ?? []) {
    if (code === "pending_transcription")
      lines.unshift(`Some ${kind === "recording" ? "meetings" : "files"} wait for transcription`);
    else
      lines.push(
        `Not transcribed: ${code.startsWith(TRANSCRIPTION_FAILED) ? mediaCodeLabel(code) : reasonLabel(code)}`,
      );
  }
  return lines;
}

// ---------------------------------------------------------------------------
// The add form
// ---------------------------------------------------------------------------

/** The kinds the add form serves, in the order the form offers them. */
const SOURCE_KINDS = ["gdrive", "github", "linear", "notion", "recording", "slack"] as const;
type SourceKind = (typeof SOURCE_KINDS)[number];

/** The kinds only a shared credential reads, which the place's admins alone add: no
 *  account choice and no links-or-ids choice. */
export function sharedOnlyKind(kind: string): boolean {
  return kind === "github" || kind === "recording" || kind === "slack";
}

/** The opening of a recording source's description, whatever its scope. */
const RECORDING_CREDENTIAL =
  "Zoom cloud recording transcripts. Paste a server-to-server app's JSON credential (account_id, client_id, client_secret) with read-only scopes;";

/** What the form says about each kind: the dialog's description, what a passed check
 *  read, and what to ask for when no credential is typed. */
export const KIND_FORM: Record<SourceKind, { about: string; reads: string; noCredential: string }> = {
  gdrive: {
    about:
      "A shared folder of documents, presentations, PDFs, .pptx decks and .docx documents, including Meet notes and transcripts saved as documents. Share it read-only with a service account and paste the account's key; Loom checks the key and the folders before anything is stored.",
    reads: "The key reads the folders",
    noCredential: "Paste the service account's key.",
  },
  github: {
    about:
      "The issues of GitHub repositories, and their pull requests when you turn them on, with their comments, read through an installation of a GitHub App with read-only access to issues and metadata, and to pull requests for those. Loom checks the installation and every repository before anything is stored, and refuses an installation that can write. A private repository needs your statement that this namespace's readers are its intended audience.",
    reads: "The App reads the repositories",
    noCredential: "Paste the App's private key.",
  },
  linear: {
    about:
      "A project tracker's projects' documents, or its teams' issues with their comments, projects, project updates and project documents. Paste a read-only API key of an account that sees them, or an app's client credentials; Loom checks the credential, and the projects or teams, before anything is stored. A private team's issues are left out unless Private teams says who reads them.",
    reads: "The credential reads the projects",
    noCredential: "Paste the read-only API key.",
  },
  notion: {
    about:
      "A page store's pages and databases, or everything shared with its integration. Share them with an integration that has read content access and paste its token; Loom checks the token and every page and database before anything is stored.",
    reads: "The token reads the pages and databases",
    noCredential: "Paste the integration token.",
  },
  recording: {
    about: `${RECORDING_CREDENTIAL} Loom checks it and every meeting id before anything is stored. For Meet notes and transcripts, choose Google Drive.`,
    reads: "The credential reads the meetings",
    noCredential: "Paste the read-only credential.",
  },
  slack: {
    about:
      "The threads of public Slack channels, read with the bot token of an internal app you created in your workspace, with channels:history and channels:read. Add users:read and users:read.email to show names and match people exactly, and reactions:read for an opt-out reaction. Loom refuses a token that can read private channels or direct messages, or that can write. Invite the app to each channel.",
    reads: "The token reads",
    noCredential: "Paste the app's bot token.",
  },
};

/** What a github add says under the App's fields. */
export const GITHUB_INSTALLATION_HELP =
  "An installation with read-only access to issues and metadata, and nothing more. Loom mints a short-lived token from the key when it reads and keeps it only in memory.";

/** A private slack source's description, in place of `KIND_FORM.slack.about`. */
export const SLACK_PRIVATE_ABOUT =
  "The threads of private Slack channels, read with the bot token of an internal app you created in your workspace, with channels:history, channels:read, groups:history, groups:read, users:read and users:read.email. Add reactions:read for an opt-out reaction. Loom refuses a token that can read direct messages, or that can write. Invite the app to each channel.";

/** What the Private channels section of a slack add says. */
export const SLACK_PRIVATE_WORDS = {
  legend: "Private channels",
  read: "Read private channels instead of public ones",
  readHelp:
    "A namespace reads either the public or the private channels of one workspace. Who reads the copies is set now and cannot be changed later.",
  access: "Who can find the copies",
  members: "Members of each channel",
  membersHint: "Each copy is readable by the channel's current members only; people who leave lose it.",
  namespace: (title: string) => `Everyone with access to ${title}`,
  namespaceHint: "Includes people who are not members of the channel.",
  /** Under the choice where the list does not offer member access: sign-in is on, so the
   *  deployment has mirrored sources off or not ready on every server yet. */
  membersOff: "Members of each channel needs mirrored sources, which are off or not ready yet on this deployment.",
  /** The same, on a deployment that runs without sign-in. */
  membersSignInOff: "Members of each channel needs sign-in, which this deployment has off.",
  attest: (title: string) => `The readers of ${title} are the intended audience of these channels`,
  restrict:
    "Private channels need a restricted namespace. A person with a direct admin grant here restricts it with this command, which cannot be undone:",
  command: (namespace: string) => `loom namespace set ${namespace} classification=restricted --apply`,
  guide: "Restricted namespaces",
};

/** The statement a person attests for a tracker source whose private teams every reader
 *  of the namespace reads: the server's PRIVATE_TEAMS_ATTESTATION, whose hash the stored
 *  attestation holds. */
export const PRIVATE_TEAMS_ATTESTATION =
  "Every reader of this namespace may read the issues of the tracker's private teams this source reads.";

/** What the Private teams choice of a tracker source of teams says, on the add form and,
 *  read-only, in Edit items. */
export const PRIVATE_TEAMS_WORDS = {
  legend: "Private teams",
  leaveOut: "Leave out",
  leaveOutHint: "A private team's issues are not read.",
  members: "Members of each private team",
  membersHint:
    "Each private team's issues are readable by that team's members, as the last sync read them; people who leave the team lose them.",
  namespace: "Every reader of the namespace",
  namespaceHint: "Includes people who are not members of the team.",
  fixed: "Who reads the private teams is set when the source is added and cannot be changed later.",
  /** Edit items' stored state of a source that leaves private teams out. */
  leftOut: "Left out, so their issues are not read",
  /** Edit items' note under the stored state, by whether the source holds the statement. */
  change:
    "Set when the source was added; to change it, remove the source, which retires its copies, then add a new one.",
  withdraw:
    "Set when the source was added, with the statement that every reader of the namespace may read the private teams' issues; to withdraw the statement, remove the source, which retires its copies, then add a new one that leaves private teams out or keeps them for their members.",
};

/** A stored tracker source's private teams in words, by who reads them; "" leaves them
 *  out. */
export function privateTeamsWords(access: PrivateAccess | ""): string {
  if (access === "members") return PRIVATE_TEAMS_WORDS.members;
  if (access === "namespace") return PRIVATE_TEAMS_WORDS.namespace;
  return PRIVATE_TEAMS_WORDS.leftOut;
}

/** What the Archived issues choice of a tracker source of teams says. */
export const ARCHIVED_WORDS = {
  label: "Archived issues",
  keep: "Keep",
  keepHint: "An archived issue stays, marked archived.",
  retire: "Retire",
  retireHint: "An archived issue is removed from Loom at the next sync.",
};

export const ARCHIVED_OPTIONS: readonly { value: ArchivedChoice; label: string; hint: string }[] = [
  { value: "keep", label: ARCHIVED_WORDS.keep, hint: ARCHIVED_WORDS.keepHint },
  { value: "retire", label: ARCHIVED_WORDS.retire, hint: ARCHIVED_WORDS.retireHint },
];

/** A tracker source's private teams and archived issues as its entry answers them; null
 *  for a source that takes neither (another kind, project items, an older server, or a
 *  caller shown no options). */
export function trackerOptions(
  s: Pick<KnowledgeSource, "kind" | "kind_options">,
): { archived: ArchivedChoice; privateTeams: PrivateAccess | "" } | null {
  const o = s.kind === "linear" ? s.kind_options : null;
  if (!o || (o.archived !== "keep" && o.archived !== "retire")) return null;
  const access = o.private_teams?.access;
  return { archived: o.archived, privateTeams: access === "members" || access === "namespace" ? access : "" };
}

/** Add choices name the active stores; stored recordings keep their generic kind label. */
export const KIND_OPTIONS = SOURCE_KINDS.map((k) => ({
  value: k,
  label: k === "recording" ? "Zoom transcripts" : k === "slack" || k === "github" ? KIND_LABEL[k] : PROVIDER_LABELS[k],
}));

/** A file type a Drive source's `include` takes: its key, the pattern the form shows for
 *  it, and any other extension the form takes for it. */
export interface FileType {
  value: string;
  pattern: string;
  also?: readonly string[];
}

/** The file types a Drive source's `include` takes, in the server's order
 *  (GDRIVE_MIME_TYPES, then GDRIVE_MEDIA_KINDS). Google's own files have no extension:
 *  they take the ones the Drive desktop client shows for them. The list is closed: the
 *  server lists Drive by MIME type, each type has an extractor, and audio and video,
 *  which take every audio or video file, go to the deployment's transcriber. */
export const FILE_TYPES: readonly FileType[] = [
  { value: "docs", pattern: "*.gdoc" },
  { value: "slides", pattern: "*.gslides" },
  { value: "pdf", pattern: "*.pdf" },
  { value: "pptx", pattern: "*.pptx" },
  { value: "docx", pattern: "*.docx" },
  { value: "sheets", pattern: "*.gsheet" },
  { value: "xlsx", pattern: "*.xlsx" },
  { value: "md", pattern: "*.md", also: ["markdown"] },
  { value: "txt", pattern: "*.txt" },
  { value: "csv", pattern: "*.csv" },
  { value: "html", pattern: "*.html", also: ["htm"] },
  {
    value: "audio",
    pattern: "*.mp3",
    also: ["m4a", "aac", "oga", "ogg", "opus", "wav", "flac", "weba"],
  },
  { value: "video", pattern: "*.mp4", also: ["m4v", "mov", "webm"] },
];

/** The kinds a folder takes unless its form says otherwise: the server's default
 *  `include` (GDRIVE_DEFAULT_INCLUDE), which leaves .docx, the spreadsheets and the text
 *  files out. */
export const DEFAULT_INCLUDE = ["docs", "slides", "pdf", "pptx"] as const;

/** The patterns of `include`, in FILE_TYPES order, comma-separated; a key this dashboard
 *  does not know is kept as it came, last. */
export function fileTypePatterns(include: readonly string[]): string {
  const known = FILE_TYPES.filter((t) => include.includes(t.value)).map((t) => t.pattern);
  const other = include.filter((k) => !FILE_TYPES.some((t) => t.value === k));
  return [...known, ...other].join(", ");
}

/** What the File types field holds for a new source: DEFAULT_INCLUDE's patterns. */
export const DEFAULT_FILE_TYPES = fileTypePatterns(DEFAULT_INCLUDE);

/** Every extension the form takes, to the key it names. */
const FILE_TYPE_BY_EXTENSION: ReadonlyMap<string, string> = new Map(
  FILE_TYPES.flatMap((t) => [t.pattern.slice(2), ...(t.also ?? [])].map((ext) => [ext, t.value] as const)),
);

/** The File types field read: the keys it names in FILE_TYPES order, each once; the
 *  extensions Loom does not read (".zip"); and the tokens that name no type, each as
 *  typed: a file's name ("report.pdf"), a path ("docs/*.pdf") or a wildcard ("*"). */
export interface ParsedFileTypes {
  include: string[];
  unknown: string[];
  notTypes: string[];
}

/** Reads the patterns typed into the File types field, separated by commas, semicolons
 *  (a file dialog's `*.pdf;*.docx`) or spaces. Each may be written `*.ext`, `.ext` or
 *  `ext`, in any case, or as its `include` key (`docs`, `slides`, `sheets`), the name the
 *  API and the CLI give it. */
export function parseFileTypes(text: string): ParsedFileTypes {
  const named = new Set<string>();
  const unknown = new Set<string>();
  const notTypes = new Set<string>();
  for (const token of text.split(/[\s,;]+/).filter(Boolean)) {
    const ext = token.toLowerCase().replace(/^\*?\./, "");
    const value = FILE_TYPE_BY_EXTENSION.get(ext) ?? FILE_TYPES.find((t) => t.value === token.toLowerCase())?.value;
    if (value) named.add(value);
    // A dot left after the leading one is a file's name, not its type.
    else if (!ext || /[.*?\/\\[\]{}]/.test(ext)) notTypes.add(token);
    else unknown.add(`.${ext}`);
  }
  return {
    include: FILE_TYPES.filter((t) => named.has(t.value)).map((t) => t.value),
    unknown: [...unknown],
    notTypes: [...notTypes],
  };
}

/** The kinds of `include` that take every file of their media type, each transcribed. */
const MEDIA_KINDS = ["audio", "video"] as const;

/** What the File types field says once it names audio or video: every file of the kind
 *  is pulled and transcribed where the deployment can, and Check warns where it cannot.
 *  "" when the field names neither kind. */
export function mediaKindsNotice(include: readonly string[]): string {
  const kinds = MEDIA_KINDS.filter((k) => include.includes(k));
  if (!kinds.length) return "";
  return `Every ${andList(kinds)} file is pulled, whatever its extension, and transcribed where this deployment has a speech-to-text service it can run or pay for and a daily quota above 0 for this namespace; Check warns when it has none.`;
}

/** The File types field's refusal when it names no type. */
export const NO_FILE_TYPE = "Name at least one file type.";

/** The types Loom reads, as the field's refusal ends with them. */
export const FILE_TYPES_SUPPORTED = `Use ${FILE_TYPES.slice(0, -1)
  .map((t) => t.pattern)
  .join(", ")} or ${FILE_TYPES.at(-1)?.pattern}.`;

/** What keeps the File types field from being sent; "" when every pattern names a type
 *  and at least one does. */
export function fileTypesProblem(text: string): string {
  const { include, unknown, notTypes } = parseFileTypes(text);
  const problems: string[] = [];
  if (notTypes.length)
    problems.push(
      `${andList(notTypes)} ${notTypes.length > 1 ? "are not file types" : "is not a file type"}: name each file type, such as *.pdf, not a file name, a path or a wildcard.`,
    );
  if (unknown.length) problems.push(`Loom can't read ${andList(unknown)} files from Drive.`);
  if (problems.length) return problems.join(" ");
  return include.length ? "" : NO_FILE_TYPE;
}

/** The File types field with `value`'s pattern added at its end; unchanged when it names
 *  that type already. */
export function addFileType(text: string, value: string): string {
  const type = FILE_TYPES.find((t) => t.value === value);
  if (!type || parseFileTypes(text).include.includes(value)) return text;
  const typed = text.trim().replace(/[,;]$/, "").trimEnd();
  return typed ? `${typed}, ${type.pattern}` : type.pattern;
}

/** Every type a Drive source's `include` takes, in the server's order. */
export const ALL_FILE_TYPES: readonly string[] = FILE_TYPES.map((t) => t.value);

/** The All file types checkbox as the File types field stands: checked when the field
 *  names every type, mixed when it names some. */
export function allFileTypesChecked(text: string): boolean | "indeterminate" {
  const named = parseFileTypes(text).include.length;
  if (named === ALL_FILE_TYPES.length) return true;
  return named > 0 ? "indeterminate" : false;
}

/** The File types field once All file types is pressed. Ticked, it holds every type's
 *  pattern by name, audio and video included, never one that stands for all, so a type a
 *  later server reads is pulled only once an admin names it. Unticked, it holds `before`,
 *  the field as it stood at the tick, when that passes the field's checks, and the default
 *  types otherwise, so it never ends empty. */
export function pressAllFileTypes(text: string, before: string): string {
  if (allFileTypesChecked(text) !== true) return fileTypePatterns(ALL_FILE_TYPES);
  return fileTypesProblem(before) ? DEFAULT_FILE_TYPES : before;
}

/** What a tracker source reads: its projects' documents, or teams or the whole workspace. */
export const LINEAR_SCOPE_OPTIONS = [
  { value: "projects", label: "Projects", hint: "The documents of each project named" },
  { value: "teams", label: "Teams", hint: "The issues of each team named, and what it names beside them" },
  { value: "workspace", label: "Whole workspace", hint: "Every team the key sees" },
] as const;
export type LinearScope = (typeof LINEAR_SCOPE_OPTIONS)[number]["value"];

/** How a shared tracker source signs in: an API key, or an app's client credentials, whose
 *  read-only token the server mints and never stores. */
export const LINEAR_CREDENTIAL_OPTIONS = [
  { value: "key", label: "API key" },
  { value: "app", label: "App client credentials" },
] as const;
export type LinearCredential = (typeof LINEAR_CREDENTIAL_OPTIONS)[number]["value"];

/** The data sets a tracker team or workspace item takes (the server's LINEAR_DATA_SETS),
 *  with the words the form shows. Customer requests are offered on a restricted namespace
 *  alone. */
export const LINEAR_DATA_SETS = [
  { value: "issues", label: "Issues and their comments" },
  { value: "projects", label: "Projects" },
  { value: "project_updates", label: "Project updates" },
  { value: "documents", label: "Project documents" },
  { value: "customer_requests", label: "Customer requests" },
] as const;

/** The data sets a team or workspace item reads unless its form says otherwise: the server's
 *  LINEAR_DEFAULT_INCLUDE, every one but customer requests. */
export const LINEAR_DEFAULT_INCLUDE = ["issues", "projects", "project_updates", "documents"] as const;

/** A tracker source's team items, at most: the server's MAX_TEAMS. */
export const MAX_TEAMS = 100;

/** Each kind's id fields live side by side, so switching the kind keeps them; only the
 *  chosen kind's are sent, and the credential is cleared. `credentialMode` is the account:
 *  `worker` is a worker subject's connection, whose fields are an `AssignmentDraft` and
 *  which is never sent through `sourceAddBody`. */
export interface SourceForm {
  name: string;
  kind: SourceKind;
  /** The Who reads pick, an offer's `access` from the check; "" until picked. */
  access: string;
  credentialMode: "shared" | "connected" | "worker";
  inputMode: "ids" | "links";
  links: string;
  /** gdrive: folder ids or folder links, one per line or comma-separated. */
  folders: string;
  /** gdrive: the file types to pull as typed, patterns separated by commas, semicolons or
   *  spaces (`parseFileTypes`). */
  fileTypes: string;
  /** linear: project ids (UUIDs). */
  projects: string;
  /** linear, shared credential: what the source reads (projects, teams or the workspace). */
  linearScope: LinearScope;
  /** linear, teams: team keys (ENG) or team ids, one per line or comma-separated. */
  teams: string;
  /** linear, teams or workspace: the data sets each item reads, in LINEAR_DATA_SETS order. */
  linearInclude: string[];
  /** linear, teams or workspace: who reads the private teams' issues; "" leaves them out. */
  privateTeams: "" | PrivateAccess;
  /** linear, namespace access: the person attested `PRIVATE_TEAMS_ATTESTATION`. */
  privateTeamsAttested: boolean;
  /** linear, teams or workspace: whether an archived issue is kept or retired. */
  archived: ArchivedChoice;
  /** github and linear, teams or workspace: the history fields ticked; null keeps the kind's
   *  default, which the add then leaves out. */
  historyFields: string[] | null;
  /** notion: page ids and database ids, or their links. */
  pages: string;
  databases: string;
  /** notion, shared credential: read everything shared with the integration instead. */
  notionWorkspace: boolean;
  /** notion, workspace: the data sources (ids or links) and creators (ids) kept out, one
   *  per line. */
  excludedDataSources: string;
  excludedCreators: string;
  /** recording: whose meetings it reads: listed meetings, named people or the whole account. */
  recordingScope: RecordingScope;
  /** recording: Zoom meeting ids. */
  meetings: string;
  /** recording, named people: store user ids or emails, one per line. */
  people: string;
  /** recording, named people or the whole account: the people left out, one per line. */
  excludedPeople: string;
  /** recording, named people or the whole account: the days it reads back, as typed. */
  recordingBackfillDays: string;
  /** recording: which transcripts it reads. */
  recordingTranscripts: RecordingTranscripts;
  /** recording: whether it copies the meeting store's summary of each meeting. */
  recordingSummaries: boolean;
  /** recording: whether a settled meeting with no transcript is transcribed from its
   *  audio. */
  recordingTranscribe: boolean;
  /** recording: who reads the copies; "" until chosen, which a scope other than listed
   *  meetings needs before it is checked. */
  audience: "" | RecordingAudience;
  /** recording, only attendees: group emails whose members read every copy, one per line. */
  audienceGroups: string;
  /** recording, named people or the whole account: the person said the people whose
   *  meetings it reads were given the notice; cleared by `noticeFormChange`. */
  participantsNotified: boolean;
  /** slack: channel links or ids, one per line. */
  channels: string;
  /** slack: the days of earlier threads to read, as typed. */
  backfillDays: string;
  /** slack: the person said each channel's members were told; cleared by `slackFormChange`. */
  membersNotified: boolean;
  /** slack: who reads the copies of the private channels it reads; "" reads public channels. */
  privateChannels: "" | PrivateAccess;
  /** slack, namespace access: the person said the namespace's readers are the audience. */
  audienceAttested: boolean;
  /** slack: a contact for removal requests, added to the notice shown; never sent. */
  contact: string;
  /** slack: Follow channels, and its include and exclude patterns as typed, one a line. */
  follow: boolean;
  followInclude: string;
  followExclude: string;
  /** slack: Propose channels by name, and its patterns as typed, one a line. */
  propose: boolean;
  proposeInclude: string;
  proposeExclude: string;
  /** github: the App's id (or client id) and the installation's id; the App's private key
   *  is `credential`. */
  githubAppId: string;
  githubInstallationId: string;
  /** github: repositories as `owner/name` or their links, one per line. */
  repositories: string;
  /** github: whether every repository named reads its pull requests too. Off for a new source. */
  pulls: boolean;
  /** github: the ignore lists every repository named takes, comma-separated as typed. */
  ignoreLabels: string;
  ignoreIssueAuthors: string;
  ignoreCommentAuthors: string;
  /** github: the person stated this namespace's readers are the audience of the private
   *  repositories the check found; cleared by `githubFormChange`. */
  privateAttested: boolean;
  /** Held in the dialog only: sent with add, never shown back. */
  credential: string;
  /** linear, shared credential: an API key in `credential`, or an app's client id and
   *  secret, sent as one JSON credential and held as `credential` is. */
  linearCredential: LinearCredential;
  clientId: string;
  clientSecret: string;
  /** Shared credential only: whether decisions are mined from the documents; the default
   *  for the source's origin sends nothing. */
  mineDecisions: MiningChoice;
  /** Shared rolling source only: whether an admin turned mining on, which is off for a new
   *  source: a rolling source is mined only when sent on. */
  mineRolling: boolean;
  /** Shared credential only: the repository its documents describe (`repoValue`); "" none. */
  repo: string;
  /** Shared credential only: whether its documents are to be tagged `author:<name>`. */
  authorTags: AuthorTagsChoice;
  /** Shared gdrive only: whether each file's copy ends with its comments. Off for a new source. */
  comments: boolean;
  /** recording: whether citations carry each meeting's Zoom share link; on for a new source. */
  recordingLinks: boolean;
  /** Shared credential on a kind that takes retention (`RETENTION_KINDS`): Delete
   *  automatically, the days as typed, and on gdrive what it reaches. Off for a new source. */
  retentionOn: boolean;
  retentionDays: string;
  retentionScope: "discussions" | "all";
  /** Shared recording source: delete the transcripts Zoom deletes, from the first sync
   *  pass. Off for a new source. */
  followStore: boolean;
  /** Shared or connected: the tier field's value (`INHERIT` for the deployment's), and a
   *  namespace admin's override reason, sent with a tier only. */
  tier: string;
  tierReason: string;
  /** Shared: why the source is kept beside another registration of its upstream, which a
   *  check's `already_registered` warning asks for; sent when it holds text. */
  duplicateReason: string;
}

/** Sets one field of a source form; each form's fields take it. */
export type SetField = <K extends keyof SourceForm>(key: K, value: SourceForm[K]) => void;

/** A github repository's ignore lists as a form types them, comma-separated. */
export type IgnoreLists = Pick<SourceForm, "ignoreLabels" | "ignoreIssueAuthors" | "ignoreCommentAuthors">;
/** What every repository a github form adds takes: its pull requests and ignore lists. */
export type RepositoryOptions = Pick<SourceForm, "pulls"> & IgnoreLists;
/** Those options before a person sets one: no pull requests and no ignore list. */
export const REPOSITORY_DEFAULTS: Readonly<RepositoryOptions> = {
  pulls: false,
  ignoreLabels: "",
  ignoreIssueAuthors: "",
  ignoreCommentAuthors: "",
};

/** Whether the form adds a tracker source of team or workspace items: a shared one. */
export function linearTeams(f: SourceForm): boolean {
  return f.kind === "linear" && f.credentialMode === "shared" && f.linearScope !== "projects";
}

/** Why the new shared source the form adds is never mined, shown in place of its mining
 *  control, whose choice the add then leaves out: a rolling source whose copies each have
 *  their own readers (`addedPerItem`), which the server never mines under a window (its
 *  `mining.refusal`); "" when it may be mined, any other rolling one by its own switch. */
export function addedNotMined(f: SourceForm): string {
  return isRolling({ kind: f.kind }) && addedPerItem(f) ? ROLLING_NOT_MINED : "";
}

/** Whether the decisions mined from the new shared source are read only by the people each
 *  item's list admits (`minesPerItem` of the source the add stores): its Who reads pick is
 *  mirrored or observed, or it is kept for its channels' or teams' members or its
 *  meetings' attendees. */
export function addedPerItem(f: SourceForm): boolean {
  const members = f.kind === "slack" ? f.privateChannels === "members" : linearTeams(f) && f.privateTeams === "members";
  return PER_ITEM_ACCESS.has(f.access) || members || attendeesOnly(f);
}

/** The `mine_decisions` an add sends: the switch for On and Off, none for the default for
 *  the source's origin or for a source never mined. A rolling source takes no default: it
 *  sends true when its own switch is on, and nothing otherwise. */
function addMiningBody(f: SourceForm): { mine_decisions?: boolean } {
  if (addedNotMined(f)) return {};
  if (isRolling({ kind: f.kind })) return f.mineRolling ? { mine_decisions: true } : {};
  return f.mineDecisions === "default" ? {} : { mine_decisions: f.mineDecisions === "on" };
}

/** Whether the form sends an app's client credentials: a shared tracker source whose
 *  credential is the app's. */
export function linearApp(f: SourceForm): boolean {
  return f.kind === "linear" && f.credentialMode === "shared" && f.linearCredential === "app";
}

/** The credential an add sends: the one typed, or an app's client id and secret as the JSON
 *  object the server reads. */
export function sourceCredential(f: SourceForm): string {
  if (f.kind === "github") return githubCredential(f);
  return linearApp(f)
    ? JSON.stringify({ client_id: f.clientId.trim(), client_secret: f.clientSecret.trim() })
    : f.credential.trim();
}

/** Every credential field of the form, empty: what a switch of kind or account clears. */
export const CLEARED_CREDENTIAL = { credential: "", clientId: "", clientSecret: "" } as const;

/** The form of a second tracker source that reads only the customer requests of `form`'s
 *  teams or workspace, with its credential: the place `form` is added to does not read
 *  them, and a restricted place picked for this one does. */
export function customerRequestsForm(form: SourceForm): SourceForm {
  return {
    ...emptySourceForm(),
    kind: "linear",
    credentialMode: "shared",
    name: form.name ? `${form.name}-requests` : "",
    linearScope: form.linearScope,
    teams: form.teams,
    linearInclude: ["customer_requests"],
    linearCredential: form.linearCredential,
    credential: form.credential,
    clientId: form.clientId,
    clientSecret: form.clientSecret,
  };
}

/** A tracker form's data sets with `set` ticked or unticked, in LINEAR_DATA_SETS order. */
export function toggleLinearInclude(include: readonly string[], set: string): string[] {
  const next = include.includes(set) ? include.filter((d) => d !== set) : [...include, set];
  return LINEAR_DATA_SETS.map((o) => o.value).filter((v) => next.includes(v));
}

/** The team keys and ids typed: an id lower-cased, a key upper-cased, as the server stores
 *  them; duplicates dropped. */
export function teamRefs(text: string): string[] {
  return pieces(text, ANY_SPACE, (p) => (TRACKER_ID_RE.test(p.toLowerCase()) ? p.toLowerCase() : p.toUpperCase()));
}

/** The team or workspace items a tracker form sends, each with its data sets unless they
 *  are the default ones. */
export function linearItems(f: SourceForm): Record<string, unknown>[] {
  const include =
    f.linearInclude.join(",") === LINEAR_DEFAULT_INCLUDE.join(",") ? {} : { include: [...f.linearInclude] };
  if (f.linearScope === "workspace") return [{ type: "workspace", ...include }];
  return teamRefs(f.teams).map((ref) =>
    TRACKER_ID_RE.test(ref) ? { type: "team", id: ref, ...include } : { type: "team", key: ref, ...include },
  );
}

/** Whether a source's item is a tracker team or the workspace, whose data sets the edit
 *  dialog changes in place. */
export function isTrackerItem(item: Record<string, unknown>): boolean {
  return item.type === "team" || item.type === "workspace";
}

/** A tracker source's data sets by the names the form shows them, in the order given; a
 *  value this build does not know is shown as it is. */
export function linearDataSetNames(sets: readonly string[]): string {
  return sets.map((d) => LINEAR_DATA_SETS.find((o) => o.value === d)?.label ?? d).join(", ");
}

/** A tracker item's data sets as the server reads them: its `include`, else the default. */
export function trackerItemSets(item: Record<string, unknown>): string[] {
  const raw = item.include;
  return Array.isArray(raw) ? raw.filter((d): d is string => typeof d === "string") : [...LINEAR_DEFAULT_INCLUDE];
}

/** A tracker item's row in the edit dialog: the team's name and key as the source's teams
 *  answer them, else the stored item without its data sets. */
export function trackerItemText(item: Record<string, unknown>, teams: readonly KnowledgeSourceTeam[] = []): string {
  if (item.type === "workspace") return "Whole workspace";
  const team = teams.find((t) => t.id === item.id);
  if (team) return `Team ${team.name} (${team.key})`;
  const { include: _, ...rest } = item;
  return sourceItemText(rest);
}

/** The tracker items whose data sets `sets` (by row) changes, as an update's `add_items`
 *  sends them: each with its whole `include`, which replaces the held one. A row selected
 *  for removal is left out, and so are customer requests on a place read as `standard`,
 *  where the server refuses them; while the place is unread, a held set stays. */
export function trackerSetChanges(
  items: readonly Record<string, unknown>[],
  sets: Readonly<Record<number, readonly string[]>>,
  removed: readonly number[],
  standard: boolean,
): Record<string, unknown>[] {
  return items.flatMap((item, index) => {
    const next = sets[index];
    if (!isTrackerItem(item) || removed.includes(index) || next === undefined) return [];
    if (next.join(",") === trackerItemSets(item).join(",")) return [];
    return [{ ...item, include: next.filter((d) => !standard || d !== "customer_requests") }];
  });
}

function linearTeamProblems(f: SourceForm): string[] {
  const problems: string[] = [];
  if (f.linearScope === "teams") {
    const refs = teamRefs(f.teams);
    if (refs.length === 0) problems.push("Add at least one team.");
    if (refs.length > MAX_TEAMS) problems.push(`At most ${MAX_TEAMS} teams.`);
    const bad = refs.filter((r) => !TRACKER_ID_RE.test(r) && !TEAM_KEY_RE.test(r));
    if (bad.length > 0) problems.push(`Not a team key or id: ${bad.join(", ")}.`);
  }
  if (f.linearInclude.length === 0) problems.push("Pick at least one data set.");
  if (f.privateTeams === "namespace" && !f.privateTeamsAttested)
    problems.push("Tick the statement under Private teams, or choose another option.");
  return problems;
}

export function emptySourceForm(): SourceForm {
  return {
    name: "",
    kind: "gdrive",
    access: "",
    credentialMode: "shared",
    inputMode: "ids",
    links: "",
    folders: "",
    fileTypes: DEFAULT_FILE_TYPES,
    projects: "",
    linearScope: "projects",
    teams: "",
    linearInclude: [...LINEAR_DEFAULT_INCLUDE],
    privateTeams: "",
    privateTeamsAttested: false,
    archived: "keep",
    historyFields: null,
    pages: "",
    databases: "",
    notionWorkspace: false,
    excludedDataSources: "",
    excludedCreators: "",
    recordingScope: "ids",
    meetings: "",
    people: "",
    excludedPeople: "",
    recordingBackfillDays: String(BACKFILL_DAYS),
    recordingTranscripts: "all",
    recordingSummaries: false,
    recordingTranscribe: false,
    audience: "",
    audienceGroups: "",
    participantsNotified: false,
    channels: "",
    backfillDays: "30",
    membersNotified: false,
    privateChannels: "",
    audienceAttested: false,
    contact: "",
    follow: false,
    followInclude: "",
    followExclude: "",
    propose: false,
    proposeInclude: "",
    proposeExclude: "",
    githubAppId: "",
    githubInstallationId: "",
    repositories: "",
    ...REPOSITORY_DEFAULTS,
    privateAttested: false,
    credential: "",
    linearCredential: "key",
    clientId: "",
    clientSecret: "",
    mineDecisions: "default",
    mineRolling: false,
    repo: "",
    authorTags: "default",
    comments: false,
    recordingLinks: true,
    retentionOn: false,
    retentionDays: "30",
    retentionScope: "discussions",
    followStore: false,
    tier: INHERIT,
    tierReason: "",
    duplicateReason: "",
  };
}

// The server's rules (server/knowledge/domain/sources.py), checked here so Check stays
// off until the server would read the config; the server checks them again.
const NAME_RE = /^[a-z][a-z0-9_-]{1,31}$/;
const FOLDER_ID_RE = /^[A-Za-z0-9_-]{10,128}$/;
// A tracker project's or team's id (the server's TRACKER_ID_RE).
const TRACKER_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const TEAM_KEY_RE = /^[A-Z0-9_-]{1,16}$/;
const PAGE_ID_RE = /^[0-9a-f]{32}$/;
const MEETING_ID_RE = /^[0-9]{9,12}$/;
// Each kind takes 1 to 20 ids; a page store's pages and databases count together.
const MAX_IDS = 20;
/** A gdrive source's item cap: the server's `MAX_ITEMS` (server/knowledge/domain/sources.py). */
export const MAX_GDRIVE_ITEMS = 300;

// What separates the ids typed into a field: any space, comma or line break; a meeting
// id is shown with spaces inside it, so its field splits on commas and lines only.
const ANY_SPACE = /[\s,]+/;
const LINES = /[\r\n,]+/;

/** The pieces of what was typed, each normalised, empty ones and duplicates dropped. */
function pieces(text: string, separators: RegExp, normal: (piece: string) => string): string[] {
  const out: string[] = [];
  for (const piece of text.split(separators)) {
    const value = normal(piece);
    if (value && !out.includes(value)) out.push(value);
  }
  return out;
}

/** A github source's repositories, at most: the server's MAX_ITEMS. */
export const MAX_REPOSITORIES = 300;
/** A github ignore list's entries, at most, and each entry's characters: the server's
 *  MAX_IGNORE_ENTRIES and MAX_IGNORE_CHARS. */
const MAX_IGNORE_ENTRIES = 50;
const MAX_IGNORE_CHARS = 256;
const GITHUB_APP_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;
const GITHUB_REPOSITORY_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\/[A-Za-z0-9_.-]{1,100}$/;
const GITHUB_LINK_RE = /^(?:https?:\/\/)?(?:www\.)?github\.com\/([^/\s]+)\/([^/\s?#]+?)(?:\.git)?(?:[/?#].*)?$/i;

/** The repositories typed, each `owner/name`: one per line or comma-separated, or a link to
 *  the repository on github.com. Anything else is kept as typed so `githubProblems` names
 *  it; duplicates in any case are dropped, the order kept. */
export function githubRepositories(text: string): string[] {
  const seen = new Set<string>();
  return pieces(text, ANY_SPACE, (p) => {
    const linked = GITHUB_LINK_RE.exec(p);
    return linked ? `${linked[1]}/${linked[2]}` : p;
  }).filter((name) => {
    const key = name.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

/** An ignore list as typed: its entries, comma-separated or one per line. */
export function ignoreEntries(text: string): string[] {
  return pieces(text, LINES, (p) => p.trim());
}

/** Each ignore list's form field and the repository item field it is sent as. */
const IGNORE_FIELDS = [
  ["ignoreLabels", "ignore_labels"],
  ["ignoreIssueAuthors", "ignore_issue_authors"],
  ["ignoreCommentAuthors", "ignore_comment_authors"],
] as const;

/** The ignore lists `f` names, as a repository item's fields: each only with an entry. */
function ignoreListFields(f: IgnoreLists): Record<string, string[]> {
  return Object.fromEntries(
    IGNORE_FIELDS.flatMap(([key, field]) => {
      const entries = ignoreEntries(f[key]);
      return entries.length ? [[field, entries]] : [];
    }),
  );
}

/** A repository item's ignore entries under `field`. */
const heldEntries = (item: Record<string, unknown>, field: string): string[] => {
  const value = item[field];
  return Array.isArray(value) ? value.map(String) : [];
};

/** A held repository item's ignore lists, as the form types them. */
export function storedIgnoreLists(item: Record<string, unknown>): IgnoreLists {
  return Object.fromEntries(
    IGNORE_FIELDS.map(([key, field]) => [key, heldEntries(item, field).join(", ")]),
  ) as IgnoreLists;
}

/** Whether `lists` names other entries than the held repository `item` holds. */
export function ignoreListsChanged(lists: IgnoreLists, item: Record<string, unknown>): boolean {
  return IGNORE_FIELDS.some(
    ([key, field]) => ignoreEntries(lists[key]).join("\n") !== heldEntries(item, field).join("\n"),
  );
}

/** The held repository `item` with the ignore lists `lists` names in place of its own: an
 *  update's added item replaces the held one whole. */
export function withIgnoreLists(item: Record<string, unknown>, lists: IgnoreLists): Record<string, unknown> {
  const { ignore_labels: _, ignore_issue_authors: __, ignore_comment_authors: ___, ...kept } = item;
  return { ...kept, ...ignoreListFields(lists) };
}

/** The repository items a github form adds, each with `pulls` when the form reads pull
 *  requests and the ignore lists it names: a new source's, and those Edit items adds. */
export function githubItems(f: Pick<SourceForm, "repositories"> & RepositoryOptions): Record<string, unknown>[] {
  const options = { ...(f.pulls ? { pulls: true } : {}), ...ignoreListFields(f) };
  return githubRepositories(f.repositories).map((full) => {
    const [owner, name] = full.split("/");
    return { type: "repository", owner, name, ...options };
  });
}

/** What is wrong with a github form's ignore lists: the server's bounds on each. */
export function ignoreListProblems(f: IgnoreLists): string[] {
  const lists = IGNORE_FIELDS.map(([key]) => ignoreEntries(f[key]));
  const problems: string[] = [];
  if (lists.some((l) => l.length > MAX_IGNORE_ENTRIES))
    problems.push(`An ignore list holds at most ${MAX_IGNORE_ENTRIES} entries.`);
  if (lists.some((l) => l.some((e) => e.length > MAX_IGNORE_CHARS)))
    problems.push(`An ignore list's entry holds at most ${MAX_IGNORE_CHARS} characters.`);
  return problems;
}

/** What keeps a github form from being checked: the repositories, the App's id and the
 *  installation's id, and the ignore lists. */
function githubProblems(f: SourceForm): string[] {
  const names = githubRepositories(f.repositories);
  const problems = names.length ? [] : ["Add at least one repository."];
  problems.push(...repositoryProblems(names));
  if (!GITHUB_APP_ID_RE.test(f.githubAppId.trim())) problems.push("App ID: the GitHub App's id or client id.");
  if (!/^[1-9][0-9]{0,18}$/.test(f.githubInstallationId.trim()))
    problems.push("Installation ID: the number in the installation's settings address.");
  problems.push(...ignoreListProblems(f));
  return problems;
}

/** What is wrong with the repositories named, as an add or an edit takes them: no more than
 *  MAX_REPOSITORIES, each an `owner/name` GitHub takes. */
export function repositoryProblems(names: readonly string[]): string[] {
  const problems = names.length > MAX_REPOSITORIES ? [`At most ${MAX_REPOSITORIES} repositories.`] : [];
  const bad = names.filter((n) => !GITHUB_REPOSITORY_RE.test(n) || [".", ".."].includes(n.split("/")[1] ?? ""));
  if (bad.length) problems.push(`Not a repository (owner/name): ${bad.join(", ")}.`);
  return problems;
}

/** A PEM key typed into a one-line field, which drops its line breaks: its header, its body
 *  in lines of 64 and its footer again. Any other text is sent trimmed, for the server to
 *  refuse. */
export function pemKey(text: string): string {
  const found = /^\s*(-----BEGIN [A-Z ]+-----)([\s\S]*?)(-----END [A-Z ]+-----)\s*$/.exec(text);
  if (!found) return text.trim();
  const body = (found[2] ?? "").replace(/\s+/g, "");
  return [found[1], ...(body.match(/.{1,64}/g) ?? []), found[3], ""].join("\n");
}

/** A github add's credential: the App's id, the installation's id and its private key, as
 *  the JSON object the server reads. */
function githubCredential(f: SourceForm): string {
  const installation = f.githubInstallationId.trim();
  return JSON.stringify({
    app_id: f.githubAppId.trim(),
    installation_id: /^[1-9][0-9]*$/.test(installation) ? Number(installation) : installation,
    private_key: pemKey(f.credential),
  });
}

/** `next` with the private repositories' statement cleared when what it was given for
 *  changed: the repositories, the installation or its key. */
export function githubFormChange(prev: SourceForm, next: SourceForm): SourceForm {
  const moved = sourceFormFingerprint(prev) !== sourceFormFingerprint(next);
  return moved && next.privateAttested ? { ...next, privateAttested: false } : next;
}

/** The folder ids in what was typed: a bare id, or the id after `/folders/` in a pasted
 *  folder link. Duplicates are dropped, the order kept. */
export function folderIds(text: string): string[] {
  return pieces(text, ANY_SPACE, (p) => /\/folders\/([^/?#]+)/.exec(p)?.[1] ?? p);
}

/** Project ids, lower-cased as the server stores them; any other piece (a pasted link)
 *  is kept as typed, so the form can name it. */
export function projectIds(text: string): string[] {
  return pieces(text, ANY_SPACE, (p) => (TRACKER_ID_RE.test(p.toLowerCase()) ? p.toLowerCase() : p));
}

/** A bare id (dashed or not), a peek link's `p=` (pages field), or the id ending a link's
 *  last path segment; a link in the wrong field or of another host, or anything else, is
 *  kept as typed so the form names it. Lower-case without dashes; the server stores it
 *  dashed. */
function pageStoreId(piece: string, inPages: boolean): string {
  if (!piece.includes("/")) return bareId(piece) || piece;
  const link = pageStoreLink(piece);
  if (!link || (inPages ? isDatabaseLink(piece) : isPageLink(piece))) return piece;
  return (inPages && link.peek !== null ? link.peek : link.segment) || piece;
}

/** The ids a page store link names, as the server reads one, each 32 lower-case hex digits
 *  or "": the page its `p=` opens (null with no `p=`) and the id ending its last path
 *  segment, which is the whole segment or what follows the title's last `-`. Null for
 *  anything but a web link on the page store's hosts. */
function pageStoreLink(text: string): { peek: string | null; segment: string } | null {
  let url: URL;
  try {
    url = new URL(text.includes("://") ? text : `https://${text}`);
  } catch {
    return null;
  }
  const host = url.hostname;
  const web = url.protocol === "https:" || url.protocol === "http:";
  if (!web || !(host === "notion.so" || host === "www.notion.so" || host.endsWith(".notion.site"))) return null;
  const peek = url.searchParams.get("p");
  const segment = url.pathname.replace(/\/+$/, "").split("/").pop() ?? "";
  return {
    peek: peek === null ? null : (/^-?([0-9a-f]{32})$/.exec(peek.toLowerCase())?.[1] ?? ""),
    segment: /(?:^|-)([0-9a-f]{32})$/.exec(segment.toLowerCase())?.[1] ?? "",
  };
}

/** A page store id with or without dashes as its 32 lower-case hex digits, or "". */
function bareId(text: string): string {
  const hexes = text.toLowerCase().replace(/-/g, "");
  return PAGE_ID_RE.test(hexes) ? hexes : "";
}

/** A link to a database's view: a `v=` and no `p=`. */
function isDatabaseLink(piece: string): boolean {
  return /[?&]v=/.test(piece) && !/[?&]p=/.test(piece);
}

/** A peek link to a page from its parent page: a `p=` and no `v=`. */
function isPageLink(piece: string): boolean {
  return /[?&]p=/.test(piece) && !/[?&]v=/.test(piece);
}

/** Page ids; a peek link gives the page it opens. */
export function pageIds(text: string): string[] {
  return pieces(text, ANY_SPACE, (p) => pageStoreId(p, true));
}

/** Database ids; a peek link gives its database, never the page it opens. */
export function databaseIds(text: string): string[] {
  return pieces(text, ANY_SPACE, (p) => pageStoreId(p, false));
}

/** A page store source's exclusion items, at most: the server's MAX_NOTION_EXCLUSIONS. */
export const MAX_NOTION_EXCLUSIONS = 100;

/** What the page store's Workspace switch and its exclusion lists say, on the add form and
 *  in Edit items. */
export const NOTION_WORKSPACE_WORDS = {
  label: "Workspace: everything shared with the integration",
  help: "Reads every page and database row the integration can see, including pages shared with it later.",
  dataSources: "Excluded data sources (one per line)",
  dataSourcesNote: "Paste the data source's link or id.",
  creators: "Excluded creators (one per line)",
  creatorsNote: "The person's or integration's id, as the page store's member settings or API show it.",
  count: (n: number) => `${n} of ${MAX_NOTION_EXCLUSIONS} exclusions`,
  database: "This is a database: exclude its data sources instead",
  replace: (n: number) => `Exclude its ${n} data ${n === 1 ? "source" : "sources"}`,
};

/** Whether the form adds a page store source that reads everything shared with its
 *  integration: a shared one with the Workspace switch on. */
export function notionWorkspace(f: SourceForm): boolean {
  return f.kind === "notion" && f.credentialMode === "shared" && f.notionWorkspace;
}

/** The dashed id a pasted value names, as the server reads it: an id with or without
 *  dashes, or a page store link's (its `p=`, else its last path segment); "" otherwise. */
export function pageStoreDashedId(value: string): string {
  const text = value.trim();
  let hexes = bareId(text);
  if (!hexes) {
    const link = pageStoreLink(text);
    hexes = link?.peek || link?.segment || "";
  }
  return hexes ? dashed(hexes) : "";
}

/** 32 lower-case hex digits in the dashed form the server stores. */
function dashed(hexes: string): string {
  return `${hexes.slice(0, 8)}-${hexes.slice(8, 12)}-${hexes.slice(12, 16)}-${hexes.slice(16, 20)}-${hexes.slice(20)}`;
}

/** Whether a page store source's item is an exclusion. */
export function isNotionExclusion(item: Record<string, unknown>): boolean {
  return item.type === "exclude_data_source" || item.type === "exclude_creator";
}

/** The data sources and the creators a workspace source keeps out, as typed one per line:
 *  each data source as pasted (the server reads a link), each creator as its dashed id. */
export function notionExclusions(dataSources: string, creators: string): Record<string, string>[] {
  return [
    ...pieces(dataSources, ANY_SPACE, (p) => p.trim()).map((id) => ({ type: "exclude_data_source", id })),
    ...pieces(creators, ANY_SPACE, (p) => (bareId(p) ? dashed(bareId(p)) : p.trim())).map((id) => ({
      type: "exclude_creator",
      id,
    })),
  ];
}

/** What keeps a workspace source's exclusions from being sent, beside the `held` ones it
 *  keeps; [] when none does. */
export function notionExclusionProblems(dataSources: string, creators: string, held = 0): string[] {
  const items = notionExclusions(dataSources, creators);
  const problems =
    held + items.length > MAX_NOTION_EXCLUSIONS ? [`At most ${MAX_NOTION_EXCLUSIONS} exclusions in all.`] : [];
  const sources = items.filter((i) => i.type === "exclude_data_source" && !pageStoreDashedId(i.id));
  if (sources.length > 0) problems.push(`Not a data source id or link: ${sources.map((i) => i.id).join(", ")}.`);
  const people = items.filter((i) => i.type === "exclude_creator" && !bareId(i.id));
  if (people.length > 0) problems.push(`Not an id (32 hex digits): ${people.map((i) => i.id).join(", ")}.`);
  return problems;
}

/** A refusal of a database's id pasted as an excluded data source: the database's dashed
 *  id and its data sources' ids, to exclude instead; null for any other error. */
export function databaseNotDataSource(error: unknown): { database: string; dataSources: string[] } | null {
  if (!error || typeof error !== "object" || !("detail" in error)) return null;
  const detail = (error as { detail: Record<string, unknown> }).detail ?? {};
  if (detail.reason !== "database_not_data_source" || typeof detail.database !== "string") return null;
  const dataSources = Array.isArray(detail.data_sources)
    ? detail.data_sources.filter((d): d is string => typeof d === "string")
    : [];
  return { database: detail.database, dataSources };
}

/** `text` (one excluded data source a line) with the line that names `database` replaced
 *  by `dataSources`, one a line. */
export function replaceDatabaseRow(text: string, database: string, dataSources: readonly string[]): string {
  const lines = text.split(/\r?\n/);
  const at = lines.findIndex((line) =>
    pieces(line, ANY_SPACE, (p) => p.trim()).some((p) => pageStoreDashedId(p) === database),
  );
  if (at < 0) return text;
  return [...lines.slice(0, at), ...dataSources, ...lines.slice(at + 1)].join("\n");
}

/** Zoom meeting ids with the spaces they are shown with dropped (`812 3456 7890`).
 *  Any other piece is kept as typed, so the form can name it. */
export function meetingIds(text: string): string[] {
  return pieces(text, LINES, (p) => {
    const digits = p.replace(/\s+/g, "");
    return /^[0-9]{1,12}$/.test(digits) ? digits : p.trim();
  });
}

/** Meeting ids' problems. Spaced digits left whole are too long for one id; 18 or more
 *  of them (two ids of at least 9) are two ids on one line. */
function zoomProblems(ids: string[]): string[] {
  const joined = ids.filter((id) => /\s/.test(id) && /^[0-9\s]+$/.test(id) && id.replace(/\s/g, "").length >= 18);
  const rest = ids.filter((id) => !joined.includes(id));
  // Only joined runs typed: there are ids, they are just on one line.
  const problems =
    joined.length > 0 && rest.length === 0
      ? []
      : idProblems(rest, MEETING_ID_RE, "meeting id", "a meeting id (9-12 digits)");
  if (joined.length > 0) problems.push(`Put one meeting id per line, or comma-separated: ${joined.join("; ")}.`);
  return problems;
}

// ---------------------------------------------------------------------------
// A recording source read by scope (server/knowledge/domain/recording_scope.py)

/** Whose meetings a recording source reads. */
export type RecordingScope = "ids" | "users" | "account";
/** Who reads a recording source's copies. */
export type RecordingAudience = "namespace" | "participants";
/** Which transcripts a recording source reads: `all` adds the meeting transcript of a
 *  meeting with no cloud recording. */
export type RecordingTranscripts = "all" | "cloud";

export const RECORDING_SCOPE_OPTIONS: readonly { value: RecordingScope; label: string }[] = [
  { value: "ids", label: "Listed meetings" },
  { value: "users", label: "Named people" },
  { value: "account", label: "Whole account" },
];
export const TRANSCRIPT_OPTIONS: readonly { value: RecordingTranscripts; label: string }[] = [
  { value: "all", label: "All transcripts" },
  { value: "cloud", label: "Cloud recordings only" },
];
/** The summaries switch's label. */
export const SUMMARIES_LABEL = "Copy the meeting store's summary of each meeting";
/** The transcription switch's label, and what turning it on tells the people whose
 *  meetings it reads (the server's `recording_scope.TRANSCRIBE_NOTICE`). */
export const TRANSCRIBE_LABEL = "Transcribe meetings that have no transcript from their audio";
export const TRANSCRIBE_NOTICE =
  "A meeting with no transcript is transcribed from its audio by a speech-to-text service this deployment runs or calls.";
/** What Per item means for a recording source, whose meetings have no sharing list. */
export const RECORDING_PER_ITEM_LINE =
  "Only attendees: each meeting's host, its participants with an email, and the groups you name";
/** A recording audience as Who reads names it: its path in the Library column's word. */
export function recordingPathWord(audience: RecordingAudience): string {
  return pathWord({ access: audience === "participants" ? "mirrored" : "namespace" });
}
/** A recording add's Who reads choice, which is its `config.audience`: Per item with what
 *  it means for a meeting. */
export const RECORDING_WHO_READS: readonly { value: RecordingAudience; label: string; hint?: string }[] = [
  { value: "namespace", label: recordingPathWord("namespace") },
  { value: "participants", label: recordingPathWord("participants"), hint: RECORDING_PER_ITEM_LINE },
];
/** The server's `recording_scope.ATTENDEES_ONLY_TEXT`, word for word: the form shows it under
 *  Per item, and a refused control on such a source answers it. */
export const ATTENDEES_ONLY_TEXT =
  "Only attendees: this source keeps each copy where only that meeting's attendees read it, so retention, following the meeting store's deletions and recording links do not apply to it (exclusion rules and legal holds do), and its audience cannot change once it is added.";
/** The server's wire bounds of `config.users`, `config.exclude_users` and
 *  `config.audience_groups`. */
export const MAX_RECORDING_PEOPLE = 500;
export const MAX_AUDIENCE_GROUPS = 20;

/** Who reads a source only attendees read: in the review, and under the destination select. */
export const ATTENDEES_READ = "Each meeting's attendees read its copy.";
/** When a group on an attendees-only source's lists admits its members. */
export const AUDIENCE_GROUPS_HELP =
  "Each group goes on every copy's list, but the meeting store does not report who is in a group: a group admits its members only once the source takes its group evidence from the org's identity source, and nobody until then.";

/** Why the retention switch is off for a source only attendees read. */
export const ATTENDEES_NO_RETENTION = "Retention does not apply to a source only attendees read.";

/** Whether the form keeps each meeting's copy for its attendees alone. */
export function attendeesOnly(f: Pick<SourceForm, "kind" | "audience">): boolean {
  return f.kind === "recording" && f.audience === "participants";
}

/** The people a textarea names, blank lines and repeats dropped, each with the 1-based
 *  line it was read from, so a refusal naming the n-th value sent names its line. */
export function peopleLines(text: string): { values: string[]; lines: number[] } {
  const values: string[] = [];
  const lines: number[] = [];
  const seen = new Set<string>();
  text.split("\n").forEach((raw, i) => {
    const value = raw.trim();
    const key = value.includes("@") ? value.toLowerCase() : value;
    if (!value || seen.has(key)) return;
    seen.add(key);
    values.push(value);
    lines.push(i + 1);
  });
  return { values, lines };
}

/** A recording source's config by its scope: never the person's statement, which
 *  `sourceAddBody`, or the edit once its notice is ticked, adds. */
export function recordingConfig(f: SourceForm): Record<string, unknown> {
  if (f.recordingScope === "ids")
    return {
      provider: "zoom",
      ids: meetingIds(f.meetings),
      ...recordingContent(f),
      ...(f.audience === "participants" ? recordingAudience(f) : {}),
    };
  const excluded = peopleLines(f.excludedPeople).values;
  return {
    provider: "zoom",
    scope: f.recordingScope,
    ...(f.recordingScope === "users" ? { users: peopleLines(f.people).values } : {}),
    ...(excluded.length ? { exclude_users: excluded } : {}),
    backfill_days: Number(f.recordingBackfillDays.trim()),
    ...recordingContent(f),
    ...recordingAudience(f),
  };
}

/** The transcripts, summaries and transcription options, sent only off their defaults,
 *  so a source that changes none stays one an older server reads. Each is in the config,
 *  so turning one on moves the fingerprint and clears the person's statement. */
function recordingContent(f: SourceForm): Record<string, unknown> {
  return {
    ...(f.recordingTranscripts === "cloud" ? { transcripts: "cloud" } : {}),
    ...(f.recordingSummaries ? { summaries: true } : {}),
    ...(f.recordingTranscribe ? { transcribe: true } : {}),
  };
}

function recordingAudience(f: SourceForm): Record<string, unknown> {
  if (!f.audience) return {};
  const groups = peopleLines(f.audienceGroups).values;
  return {
    audience: f.audience,
    ...(f.audience === "participants" && groups.length ? { audience_groups: groups } : {}),
  };
}

/** What keeps a recording form from being checked, as the server would refuse it. */
export function recordingProblems(f: SourceForm): string[] {
  const problems = f.recordingScope === "ids" ? zoomProblems(meetingIds(f.meetings)) : scopeProblems(f);
  // Any scope sends the groups with only attendees (`recordingAudience`).
  if (f.audience === "participants" && peopleLines(f.audienceGroups).values.length > MAX_AUDIENCE_GROUPS)
    problems.push(`Groups: at most ${MAX_AUDIENCE_GROUPS}.`);
  return problems;
}

/** The problems of a recording form read by scope: its people, its window and its audience. */
function scopeProblems(f: SourceForm): string[] {
  const problems: string[] = [];
  const people = peopleLines(f.people).values;
  if (f.recordingScope === "users" && (people.length === 0 || people.length > MAX_RECORDING_PEOPLE))
    problems.push(`People: 1 to ${MAX_RECORDING_PEOPLE}, one per line.`);
  if (peopleLines(f.excludedPeople).values.length > MAX_RECORDING_PEOPLE)
    problems.push(`Excluded people: at most ${MAX_RECORDING_PEOPLE}.`);
  const days = Number(f.recordingBackfillDays.trim());
  if (!Number.isInteger(days) || days < 1 || days > MAX_BACKFILL_DAYS)
    problems.push(`Backfill: a whole number of days, 1 to ${MAX_BACKFILL_DAYS}.`);
  if (!f.audience) problems.push("Choose who reads the copies.");
  return problems;
}

/** Whether an add of the form needs the person's statement that the notice was given. */
export function needsParticipantsNotice(f: Pick<SourceForm, "kind" | "recordingScope">): boolean {
  return f.kind === "recording" && f.recordingScope !== "ids";
}

/** What the add form says of a recording source before anything is typed, by scope. */
export function recordingAbout(scope: RecordingScope): string {
  if (scope === "users")
    return `${RECORDING_CREDENTIAL} Loom checks the credential and the first 20 people before anything is stored.`;
  if (scope === "account")
    return `${RECORDING_CREDENTIAL} Loom checks the credential and counts the account's active users before anything is stored.`;
  return KIND_FORM.recording.about;
}

/** A refused recording check or add in the form's words, by the server's reason; null for
 *  a refusal the form shows as it is. `people` is the people textarea, whose line an
 *  `unknown_user` refusal's `detail.index` names. */
export function recordingRefusalText(
  detail: { reason?: unknown; index?: unknown; message?: unknown },
  f: Pick<SourceForm, "kind" | "audience" | "people">,
): string | null {
  if (detail.reason === "unknown_user" && typeof detail.index === "number") {
    const line = peopleLines(f.people).lines[detail.index];
    return line ? `People, line ${line}: not a user of this account` : null;
  }
  if (detail.reason === "mirrored_sources_off" && attendeesOnly(f))
    return "Per item (only attendees) needs mirrored sources, which are off or not ready yet on this deployment";
  if (detail.reason === "not_governable" && attendeesOnly(f)) return ATTENDEES_ONLY_TEXT;
  if (detail.reason === "too_many_users" && typeof detail.message === "string") return detail.message;
  return null;
}

/** `recordingRefusalText` of a refused call's error, whose `detail` the server answered. */
export function recordingRefusal(error: unknown, f: Pick<SourceForm, "kind" | "audience" | "people">): string | null {
  if (!error || typeof error !== "object" || !("detail" in error)) return null;
  const detail = (error as { detail: unknown }).detail;
  return detail && typeof detail === "object" ? recordingRefusalText(detail as Record<string, unknown>, f) : null;
}

/** Whether a recording config reads people's meetings (a users or account scope) rather
 *  than the meeting ids it lists. */
function readsPeople(config: Record<string, unknown> | null | undefined): boolean {
  return (config?.scope ?? "ids") !== "ids";
}

/** The walk's progress a recording source read by scope shows in its row, from its sync
 *  block: none for listed meetings, "Not listed yet" before a first turn. */
export function recordingWindowLines(
  sync: Partial<KnowledgeSourceSync>,
  config: Record<string, unknown> | null | undefined,
): string[] {
  if (!readsPeople(config)) return [];
  type Count = "users_walked" | "users_total" | "days_listed" | "days_total" | "users_not_found";
  const n = (key: Count): number => sync[key] ?? 0;
  const lines: string[] = [];
  const user = `user ${n("users_walked")} of ${n("users_total")}`;
  switch (sync.window_phase) {
    case "backfill":
      lines.push(`Backfill: ${n("days_listed")} of ${n("days_total")} days listed, ${user}`);
      break;
    case "full":
      lines.push(`Listing the last ${n("days_total")} days again: ${n("days_listed")} listed, ${user}`);
      break;
    case "incremental": {
      const at = typeof sync.window_advanced_at === "string" ? new Date(sync.window_advanced_at) : null;
      lines.push(at && !Number.isNaN(at.getTime()) ? `Up to date, listed ${at.toLocaleString()}` : "Up to date");
      break;
    }
    default:
      lines.push("Not listed yet");
  }
  if (n("users_not_found") > 0)
    lines.push(`${n("users_not_found")} users not found at the meeting store; their copies stay`);
  return lines;
}

/** A recording source's read-only rows, from its config as the list answers it: the
 *  meetings it lists, or whose meetings it reads with those left out and its window, then
 *  its transcripts and summaries and who reads the copies. The config's people and groups,
 *  and so their count, go to a namespace admin alone; the walk's user total
 *  (`recordingWindowLines`) is shown to every reader. */
export function recordingReadsRows(config: Record<string, unknown>): { label: string; value: string }[] {
  const list = (key: string) => (Array.isArray(config[key]) ? (config[key] as unknown[]).map(String) : null);
  const rows: { label: string; value: string }[] = [];
  if (readsPeople(config)) {
    const named = list("users");
    const reads =
      config.scope === "account" ? "Whole account" : named ? `Named people: ${named.length}` : "Named people";
    rows.push({ label: "Reads", value: reads });
    const excluded = list("exclude_users")?.length;
    if (excluded) rows.push({ label: "Excluded", value: String(excluded) });
    rows.push({ label: "Backfill", value: `${backfillDaysOf(config)} days` });
  } else {
    rows.push({ label: "Reads", value: `Listed meetings: ${(list("ids") ?? []).join(", ")}` });
  }
  rows.push({
    label: "Transcripts",
    value: config.transcripts === "cloud" ? "Cloud recordings only" : "All transcripts",
  });
  rows.push({ label: "Summaries", value: config.summaries === true ? "Copied" : "Not copied" });
  rows.push({
    label: "No transcript",
    value: config.transcribe === true ? "Transcribed from the audio" : "Waits for one",
  });
  // Not "Who reads", which labels the Access section's rule in the same dialog.
  rows.push({ label: "Who reads the copies", value: recordingPathWord(recordingAudienceOf(config)) });
  const groups = Array.isArray(config.audience_groups) ? config.audience_groups.map(String) : [];
  if (groups.length) rows.push({ label: "Groups", value: groups.join(", ") });
  return rows;
}

/** Who reads a recording source's copies, as its config says. */
export function recordingAudienceOf(config: Record<string, unknown> | null | undefined): RecordingAudience {
  return config?.audience === "participants" ? "participants" : "namespace";
}

/** The row menu's item that edits a recording source's meetings, people and window. */
export const EDIT_RECORDING_LABEL = "Edit settings";

/** Why the edit shows Who reads and does not change it: the server's
 *  `recording_scope.AUDIENCE_CHANGE_TEXT` word for word, with the audience named as Add a
 *  source's Who reads control names it. */
export const AUDIENCE_FIXED_TEXT =
  "Who reads cannot change on a recording source: remove the source and add it again with the other Who reads choice. The new source writes again only the meetings within its backfill_days that the meeting store still holds, and the removed source's copies retire with it. Decisions a person confirmed, pinned or edited from those copies stay where they are, so after a narrowing the namespace still reads them until a writer deletes them.";

/** The add form's recording fields as a source's stored config fills them, for its edit. */
export function recordingFormOf(config: Record<string, unknown> | null | undefined): SourceForm {
  const stored = config ?? {};
  const lines = (key: string) => (Array.isArray(stored[key]) ? (stored[key] as unknown[]).map(String).join("\n") : "");
  return {
    ...emptySourceForm(),
    kind: "recording",
    recordingScope: stored.scope === "users" || stored.scope === "account" ? stored.scope : "ids",
    meetings: lines("ids"),
    people: lines("users"),
    excludedPeople: lines("exclude_users"),
    recordingBackfillDays: String(backfillDaysOf(stored)),
    recordingTranscripts: stored.transcripts === "cloud" ? "cloud" : "all",
    recordingSummaries: stored.summaries === true,
    recordingTranscribe: stored.transcribe === true,
    audience: recordingAudienceOf(stored),
    audienceGroups: lines("audience_groups"),
  };
}

// A slack channel's id, and the links that name one (server/knowledge/domain/slack.py).
const CHANNEL_ID_RE = /^C[A-Z0-9]{6,20}$/;
// A private source's channel id also starts with G (PRIVATE_CHANNEL_ID_RE there).
const PRIVATE_CHANNEL_ID_RE = /^[CG][A-Z0-9]{6,20}$/;
const ARCHIVES_RE = /^https:\/\/[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.slack\.com\/archives\/(C[A-Za-z0-9]{6,20})\/?$/i;
const CLIENT_RE = /^https:\/\/app\.slack\.com\/client\/T[A-Za-z0-9]{6,20}\/(C[A-Za-z0-9]{6,20})\/?$/i;
// A message's link: its `p` and 16 digits, or a reply's `thread_ts`.
const MESSAGE_LINK_RE = /\/p\d{16}|thread_ts=/;
/** A slack source's channels: the server's MAX_SLACK_CHANNELS. */
export const MAX_SLACK_CHANNELS = 50;

/** How many channels a slack form may name: the follow item, when Follow channels is on,
 *  and the propose item, when Propose channels by name is on, each take one of the
 *  MAX_SLACK_CHANNELS items, as the server counts them. */
export function slackChannelCap(follow: boolean, propose = false): number {
  return MAX_SLACK_CHANNELS - (follow ? 1 : 0) - (propose ? 1 : 0);
}
/** A follow item's patterns in each of its lists, and one pattern: the server's
 *  MAX_FOLLOW_GLOBS and _GLOB_RE (MAX_GLOB_CHARS characters at most). */
export const MAX_FOLLOW_GLOBS = 20;
export const FOLLOW_GLOB_RE = /^[a-z0-9_*?-]{1,100}$/;
/** The channels one update confirms: the server's MAX_CONFIRM_CHANNELS. */
export const MAX_CONFIRM_CHANNELS = 100;
/** The channels the waiting list and the confirm dialog show a page. */
export const CHANNEL_PAGE = 50;

/** The patterns typed one a line, as the server stores them: trimmed, lower-cased, each
 *  once, empty lines left out. */
export function followPatterns(text: string): string[] {
  return [
    ...new Set(
      text
        .split(/\r?\n/)
        .map((line) => line.trim().toLowerCase())
        .filter(Boolean),
    ),
  ];
}

/** A follow item of the patterns typed. */
export function followItem(include: string, exclude: string): { type: "follow"; include: string[]; exclude: string[] } {
  return { type: "follow", include: followPatterns(include), exclude: followPatterns(exclude) };
}

/** A propose item of the patterns typed. */
export function proposeItem(
  include: string,
  exclude: string,
): { type: "propose"; include: string[]; exclude: string[] } {
  return { type: "propose", include: followPatterns(include), exclude: followPatterns(exclude) };
}

/** A propose item without an Include pattern, which the server refuses: it would offer
 *  every public channel of the workspace. */
export const PROPOSE_NEEDS_INCLUDE = "Name at least one pattern to propose.";
/** A propose item on a source of private channels, which the server refuses: it offers
 *  public channels. */
export const PROPOSE_PRIVATE = "A source of private channels proposes none: turn off Propose channels by name.";

/** What the server would refuse in one list of patterns, each line named by its number. */
function patternListProblems(label: string, text: string): string[] {
  const problems: string[] = [];
  text.split(/\r?\n/).forEach((line, index) => {
    const pattern = line.trim().toLowerCase();
    if (!pattern || FOLLOW_GLOB_RE.test(pattern)) return;
    problems.push(
      pattern.length > 100
        ? `${label}, line ${index + 1}: at most 100 characters.`
        : `${label}, line ${index + 1}: use a-z, 0-9, -, _, * and ?.`,
    );
  });
  if (followPatterns(text).length > MAX_FOLLOW_GLOBS) problems.push(`${label}: at most ${MAX_FOLLOW_GLOBS} patterns.`);
  return problems;
}

/** What the server would refuse in a follow item's patterns; [] when it takes them. */
export function followPatternProblems(include: string, exclude: string): string[] {
  return [...patternListProblems("Include", include), ...patternListProblems("Exclude", exclude)];
}

/** What the server would refuse in a propose item's patterns: a follow item's checks, and
 *  an Include that names none. */
export function proposePatternProblems(include: string, exclude: string): string[] {
  const empty = followPatterns(include).length === 0 ? [PROPOSE_NEEDS_INCLUDE] : [];
  return [...empty, ...followPatternProblems(include, exclude)];
}

/** A source's follow or propose item (`type`) from its items: its patterns, or null
 *  without one. */
export function storedPatternItem(
  items: readonly Record<string, unknown>[] | undefined,
  type: "follow" | "propose",
): {
  include: string[];
  exclude: string[];
} | null {
  const item = (items ?? []).find((i) => i.type === type);
  if (!item) return null;
  const list = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
  return { include: list(item.include), exclude: list(item.exclude) };
}

/** Whether a follow or propose item as the form would send it (null: the switch is off)
 *  differs from the one the server holds (null: none). */
export function patternItemChanged(
  sent: { include: string[]; exclude: string[] } | null,
  stored: { include: string[]; exclude: string[] } | null,
): boolean {
  if (sent === null || stored === null) return sent !== stored;
  const same = (a: string[], b: string[]) => JSON.stringify(a) === JSON.stringify(b);
  return !same(sent.include, stored.include) || !same(sent.exclude, stored.exclude);
}

/** A source's follow item from its items: its patterns, or null without one. */
export function storedFollowItem(items: readonly Record<string, unknown>[] | undefined) {
  return storedPatternItem(items, "follow");
}

/** Whether a slack form follows or proposes channels by name and names none, so its add
 *  needs no statement: nothing of a followed or offered channel is read before its notice
 *  is confirmed. */
export function slackFollowOnly(f: SourceForm): boolean {
  return f.kind === "slack" && (f.follow || f.propose) && slackChannelIds(f.channels).length === 0;
}

/** The `follow` states of the channels the waiting list shows, and is shown for: waiting
 *  for their notice, offered by the propose item, and confirmed offers waiting for the
 *  app. */
export const WAITING_STATES: readonly string[] = ["pending_notice", "proposed", "awaiting_member"];

/** The status of a read channel of a source that mines whose members were not told that a
 *  model reads it: it is read, and none of its documents is mined until an admin confirms
 *  the notice, which now says so. */
export const MINING_PENDING_NOTICE = "mining_pending_notice";

/** Whether a read channel waits for the notice that names decision mining. */
export function miningPending(c: Pick<KnowledgeSourceChannel, "status">): boolean {
  return c.status === MINING_PENDING_NOTICE;
}

/** The waiting channels a confirmation takes: all but a confirmed offer, which waits for
 *  a person to add the app. */
export function confirmable(c: Pick<KnowledgeSourceChannel, "follow" | "status">): boolean {
  return c.follow === "pending_notice" || c.follow === "proposed" || miningPending(c);
}

/** What a channel waiting for the mining notice means, wherever such channels are listed. */
export const MINING_WAIT_NOTE =
  "A channel waiting for the mining notice is read, and none of its documents is mined until you post the notice, which now says a model reads it, and confirm it.";

/** How to settle a channel waiting for the mining notice without mining it. */
export const SETTLE_UNMINED = "Not to be mined? Turn the source's decision mining off: the channel is read either way.";

/** How many read channels wait for the mining notice, as the mining switch's answer says it. */
export function miningWaitLine(n: number): string {
  return n === 1 ? "1 channel waits for the mining notice" : `${fmtInt(n)} channels wait for the mining notice`;
}

/** The waiting list's heading in a source's details, which the form, the work list and the
 *  CLI's words name. */
export const WAITING_HEADING = "Channels waiting for their notice";

/** The group of the channels waiting for the mining notice, and their state, wherever such
 *  channels are listed: the waiting list, the confirm dialog and the work list. */
export const MINING_GROUP = "Waiting for the mining notice";

/** How to settle a waiting channel without reading it, wherever waiting channels are
 *  listed. */
export const SETTLE_WITHOUT_READING =
  "Not to be read? Remove the app from the channel (it leaves this list after two syncs, nothing read), or add an exclude pattern.";

/** How to settle an offered channel without reading it. */
export const SETTLE_UNOFFERED =
  "Not to be read? Add an exclude pattern to the propose item: the channel leaves this list at once, nothing joined or read.";

/** What an offered channel needs before it is read: Loom never joins one. */
export const OFFER_NOTE =
  "A proposed channel is read once you confirm it and a person adds the app to it: Loom never joins a channel.";

/** Whether the propose item offered a channel, whatever its state: one back to its notice
 *  is settled as an offer, since removing the app does not take it off the list. */
export function offeredChannel(c: Pick<KnowledgeSourceChannel, "origin">): boolean {
  return c.origin === "propose";
}

/** Since when a waiting channel waits: for its notice, else since it was offered. */
function waitingSince(c: KnowledgeSourceChannel): string {
  return c.pending_since || c.proposed_since || "";
}

/** A source's channels waiting for their notice, offered by its propose item or waiting for
 *  the mining notice, the longest waiting first. */
export function waitingChannels(source: Pick<KnowledgeSource, "channels">): KnowledgeSourceChannel[] {
  return (source.channels ?? [])
    .filter((c) => WAITING_STATES.includes(c.follow ?? "") || miningPending(c))
    .sort((a, b) => waitingSince(a).localeCompare(waitingSince(b)) || a.name.localeCompare(b.name));
}

/** A propose item's patterns and what its last listing left, for the source's details;
 *  "" without a propose item. */
export function proposeLine(propose: KnowledgeSourcePropose | null | undefined): string {
  if (!propose) return "";
  const except = propose.exclude.length ? `, except ${propose.exclude.join(", ")}` : "";
  const counts = [
    `${fmtInt(propose.proposed)} proposed`,
    `${fmtInt(propose.awaiting)} waiting for the app`,
    ...(propose.awaiting_place ? [`${fmtInt(propose.awaiting_place)} waiting for a place under the follow limit`] : []),
    ...(propose.skipped_count ? [`${fmtInt(propose.skipped_count)} past the follow limit`] : []),
  ];
  const failed = propose.read === "failed" ? " The last listing of the public channels failed." : "";
  return `Proposes public channels named ${propose.include.join(", ")}${except}: ${counts.join(", ")}.${failed}`;
}

/** A Slack row's note of the channels waiting for their notice; "" when none waits. */
export function waitingNote(source: Pick<KnowledgeSource, "kind" | "follow">): string {
  const n = source.kind === "slack" ? (source.follow?.pending ?? 0) : 0;
  return n > 0 ? `${fmtInt(n)} waiting` : "";
}

/** The count a reader below the place's administrator is shown of the waiting channels. */
export function waitingCountLine(n: number): string {
  return n === 1
    ? "1 channel waits for an admin to confirm its notice."
    : `${fmtInt(n)} channels wait for an admin to confirm their notice.`;
}
/** The most days of earlier threads a slack source reads: the server's MAX_BACKFILL_DAYS. */
export const MAX_BACKFILL_DAYS = 3650;
/** A slack form's backfill window refused: outside 0 to MAX_BACKFILL_DAYS. */
export const BACKFILL_PROBLEM = `Read back 0 to ${MAX_BACKFILL_DAYS.toLocaleString("en-US")} days.`;

/** Whether a typed backfill window is a whole number of days from 0 to MAX_BACKFILL_DAYS. */
export function backfillDaysValid(days: string): boolean {
  const d = days.trim();
  return /^\d+$/.test(d) && Number(d) <= MAX_BACKFILL_DAYS;
}

/** The channel ids in what was typed, one per non-empty line: an id upper-cased, or the
 *  channel of an `…slack.com/archives/C…` or `app.slack.com/client/T…/C…` link. A message
 *  link, or anything else, is kept as typed so `configProblems` names it. Duplicates are
 *  dropped, the order kept. A private source (`priv`) also takes a `G` id. */
export function slackChannelIds(text: string, priv = false): string[] {
  const id = priv ? PRIVATE_CHANNEL_ID_RE : CHANNEL_ID_RE;
  return pieces(text, /[\r\n]+/, (line) => {
    const p = line.trim();
    if (!p || MESSAGE_LINK_RE.test(p)) return p;
    if (id.test(p.toUpperCase()) && !p.includes("/")) return p.toUpperCase();
    const linked = ARCHIVES_RE.exec(p)?.[1] ?? CLIENT_RE.exec(p)?.[1];
    return linked ? linked.toUpperCase() : p;
  });
}

/** What keeps a slack form's channels, follow and propose patterns and window from being
 *  checked: a source with Follow channels or Propose channels by name on may name no
 *  channel, each item takes one of the MAX_SLACK_CHANNELS items, as the server counts
 *  them, and a source of private channels proposes none. */
function slackProblems(f: SourceForm): string[] {
  const priv = f.privateChannels !== "";
  const ids = slackChannelIds(f.channels, priv);
  const problems = ids.length === 0 && !f.follow && !f.propose ? ["Add at least one channel."] : [];
  if (f.follow) problems.push(...followPatternProblems(f.followInclude, f.followExclude));
  if (f.propose) problems.push(...proposePatternProblems(f.proposeInclude, f.proposeExclude));
  if (f.propose && priv) problems.push(PROPOSE_PRIVATE);
  const cap = slackChannelCap(f.follow, f.propose);
  if (ids.length > cap) {
    const beside = [f.follow && "the follow item", f.propose && "the propose item"].filter(Boolean).join(" and ");
    problems.push(beside ? `At most ${cap} channels beside ${beside}.` : `At most ${cap} channels.`);
  }
  for (const line of ids.filter((id) => !(priv ? PRIVATE_CHANNEL_ID_RE : CHANNEL_ID_RE).test(id))) {
    problems.push(
      MESSAGE_LINK_RE.test(line)
        ? `${line}: a message link; link the channel (…/archives/C…), or exclude the thread with an exclusion rule`
        : `Not a ${priv ? "" : "public "}channel link or id: ${line}`,
    );
  }
  if (!backfillDaysValid(f.backfillDays)) problems.push(BACKFILL_PROBLEM);
  return problems;
}

export function normalisedName(name: string): string {
  return name.trim().toLowerCase();
}

/** A list of ids: at least one, at most MAX_IDS, each matching `re`. */
function idProblems(ids: string[], re: RegExp, what: string, notOne: string): string[] {
  if (ids.length === 0) return [`Add at least one ${what}.`];
  const problems = ids.length > MAX_IDS ? [`At most ${MAX_IDS} ${what}s.`] : [];
  const bad = ids.filter((id) => !re.test(id));
  if (bad.length > 0) problems.push(`Not ${notOne}: ${bad.join(", ")}.`);
  return problems;
}

function isHttpsLink(link: string): boolean {
  try {
    const url = new URL(link);
    return url.protocol === "https:" && url.hostname !== "";
  } catch {
    return false;
  }
}

/** Pasted content links, as the add form and the item editor both check them: no more
 *  links than the kind's item cap, and each a complete https address. */
export function sourceLinkProblems(kind: string, links: string[]): string[] {
  const max = kind === "gdrive" ? MAX_GDRIVE_ITEMS : kind === "slack" ? MAX_SLACK_CHANNELS : MAX_IDS;
  const problems = links.length > max ? [`Use at most ${max} links.`] : [];
  if (links.some((link) => !isHttpsLink(link))) problems.push("Use complete https links, one per line.");
  return problems;
}

function configProblems(f: SourceForm): string[] {
  if (f.kind === "slack") return slackProblems(f);
  if (f.kind === "github") return githubProblems(f);
  if (linearTeams(f)) return linearTeamProblems(f);
  if (notionWorkspace(f)) return notionExclusionProblems(f.excludedDataSources, f.excludedCreators);
  if (f.inputMode === "links" && f.kind !== "recording") {
    const links = sourceLinks(f.links);
    const problems = links.length ? [] : ["Paste at least one content link."];
    problems.push(...sourceLinkProblems(f.kind, links));
    const fileTypes = f.kind === "gdrive" ? fileTypesProblem(f.fileTypes) : "";
    if (fileTypes) problems.push(fileTypes);
    return problems;
  }
  switch (f.kind) {
    case "gdrive": {
      const problems = idProblems(folderIds(f.folders), FOLDER_ID_RE, "folder", "a folder id");
      const fileTypes = fileTypesProblem(f.fileTypes);
      if (fileTypes) problems.push(fileTypes);
      return problems;
    }
    case "linear":
      return idProblems(projectIds(f.projects), TRACKER_ID_RE, "project", "a project id (a UUID)");
    case "notion": {
      const pages = pageIds(f.pages);
      const databases = databaseIds(f.databases);
      const all = [...pages, ...databases];
      if (all.length === 0) return ["Add at least one page or database."];
      const problems = all.length > MAX_IDS ? [`At most ${MAX_IDS} pages and databases in all.`] : [];
      const linked = pages.filter(isDatabaseLink);
      if (linked.length > 0) problems.push(`Paste a database link under Databases: ${linked.join(", ")}.`);
      const pageLinks = databases.filter(isPageLink);
      if (pageLinks.length > 0) problems.push(`Paste a page link under Pages: ${pageLinks.join(", ")}.`);
      const bad = all.filter((id) => !PAGE_ID_RE.test(id) && !linked.includes(id) && !pageLinks.includes(id));
      if (bad.length > 0) problems.push(`Not an id (32 hex digits): ${bad.join(", ")}.`);
      return problems;
    }
    case "recording":
      return recordingProblems(f);
  }
}

/** What is wrong with a source's name as typed; "" when the server takes it as
 *  `normalisedName` sends it. */
export function sourceNameProblem(name: string): string {
  return NAME_RE.test(normalisedName(name))
    ? ""
    : "Name: 2-32 lower-case letters, digits, - or _, starting with a letter.";
}

/** What keeps the form from being checked, one line each; [] when it can be. */
export function sourceFormProblems(f: SourceForm): string[] {
  const problems: string[] = [];
  const name = sourceNameProblem(f.name);
  if (name) problems.push(name);
  problems.push(...configProblems(f));
  const credential = f.credential.trim();
  if (linearApp(f)) {
    if (!f.clientId.trim() || !f.clientSecret.trim()) problems.push("Paste the app's client ID and client secret.");
  } else if (f.credentialMode === "shared" && !credential) problems.push(KIND_FORM[f.kind].noCredential);
  else if (f.kind === "slack" && !credential.startsWith("xoxb-"))
    problems.push("Paste a bot token: it starts with xoxb-.");
  if (formRetention(f)) {
    const days = retentionDaysProblem(f.retentionDays);
    if (days) problems.push(days);
  }
  return problems;
}

/** Whether the add form sends a retention: Delete automatically is on, the credential is
 *  shared and the kind takes it. */
function formRetention(f: SourceForm): boolean {
  return f.retentionOn && f.credentialMode === "shared" && RETENTION_KINDS.includes(f.kind);
}

/** Whether the add form turns on deleting what Zoom deleted: a shared recording source. */
export function formFollowStore(f: SourceForm): boolean {
  return f.followStore && f.credentialMode === "shared" && f.kind === "recording" && !attendeesOnly(f);
}

/** The retention an add sends, or null for none: notion, linear and github name `all`,
 *  which the server needs there; gdrive names the scope picked; a recording source takes
 *  no scope, and names `follow_store` when it deletes what Zoom deleted. */
function addRetention(
  f: SourceForm,
): { retention_days?: number; retention_scope?: "discussions" | "all"; follow_store?: true } | null {
  const follow = formFollowStore(f) ? { follow_store: true as const } : {};
  if (!formRetention(f)) return formFollowStore(f) ? follow : null;
  const retention_days = Number(f.retentionDays.trim());
  if (allDocumentsOnly(f.kind)) return { retention_days, retention_scope: "all" };
  return f.kind === "gdrive" ? { retention_days, retention_scope: f.retentionScope } : { retention_days, ...follow };
}

/** The chosen kind's config, in the keys the server reads for it. */
function sourceConfig(f: SourceForm): Record<string, unknown> {
  switch (f.kind) {
    case "gdrive":
      return { folder_ids: folderIds(f.folders), include: parseFileTypes(f.fileTypes).include };
    case "linear":
      return { project_ids: projectIds(f.projects) };
    case "notion":
      return { page_ids: pageIds(f.pages), database_ids: databaseIds(f.databases) };
    case "recording":
      return recordingConfig(f);
    case "github":
    case "slack":
      // A slack or github source takes items, never config: `sourceAddBody` sends them.
      return {};
  }
}

/** Whether anything but the kind was typed, so the problems list can wait. */
export function sourceFormTouched(f: SourceForm): boolean {
  return [
    f.name,
    f.links,
    f.folders,
    f.projects,
    f.teams,
    f.pages,
    f.databases,
    f.excludedDataSources,
    f.excludedCreators,
    f.meetings,
    f.channels,
    f.followInclude,
    f.followExclude,
    f.proposeInclude,
    f.proposeExclude,
    f.repositories,
    f.githubAppId,
    f.githubInstallationId,
    f.ignoreLabels,
    f.ignoreIssueAuthors,
    f.ignoreCommentAuthors,
    f.credential,
    f.clientId,
    f.clientSecret,
  ].some((v) => v !== "");
}

/** Preserve each selected address; the server resolves and checks its provider and type. */
export function sourceLinks(text: string): string[] {
  return [...new Set(text.split(/\s+/).filter(Boolean))];
}

/** The tracker kind whose issue history a shared add's source reads: a github source, or a
 *  linear one of teams or the workspace; null for any other. */
export function historyKind(f: SourceForm): EventKind | null {
  if (f.credentialMode !== "shared") return null;
  return f.kind === "github" ? "github" : linearTeams(f) ? "linear" : null;
}

/** `fields` in the kind's order, each once. */
export function orderedFields(kind: EventKind, fields: readonly string[]): string[] {
  return EVENT_FIELDS[kind].filter((f) => fields.includes(f));
}

/** Whether two lists of history fields name the same fields. */
export function sameFields(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((f) => b.includes(f));
}

/** `issue_event_fields` as an add sends it: only when the ticked fields differ from the
 *  kind's default, so an add that keeps it waits for no rolling upgrade. */
export function historyFieldsBody(
  kind: EventKind | null,
  fields: readonly string[] | null,
): { issue_event_fields?: string[] } {
  if (kind === null || fields === null || sameFields(fields, DEFAULT_EVENT_FIELDS[kind])) return {};
  return { issue_event_fields: orderedFields(kind, fields) };
}

/** A stored source's history fields as its entry answers them, and its kind; null for a
 *  source that reads no issue history, or from a server that does not answer them. */
export function storedHistoryFields(
  s: Pick<KnowledgeSource, "kind" | "kind_options">,
): { kind: EventKind; fields: string[] } | null {
  const fields = s.kind_options?.issue_event_fields;
  if (!Array.isArray(fields) || (s.kind !== "github" && s.kind !== "linear")) return null;
  return { kind: s.kind, fields: orderedFields(s.kind, fields) };
}

/** A shared add's `kind_options`: the author tags chosen, on gdrive the comments ticked, on
 *  github the private repositories' statement, and on a tracker source of teams the
 *  archived issues retired and who reads the private teams, with the attestation for
 *  namespace access; none when each takes the kind's default. */
function addKindOptions(f: SourceForm): { kind_options?: KnowledgeSourceKindOptions } {
  const teams = linearTeams(f);
  const options: KnowledgeSourceKindOptions = {
    ...authorTagsBody(f.authorTags).kind_options,
    ...(f.kind === "gdrive" && f.comments ? { include_comments: true } : {}),
    ...(f.kind === "github" && f.privateAttested ? { private_repositories_attested: true } : {}),
    ...(teams && f.archived === "retire" ? { archived: "retire" as const } : {}),
    ...historyFieldsBody(historyKind(f), f.historyFields),
    ...(teams && f.privateTeams ? { private_teams: { access: f.privateTeams } } : {}),
    ...(teams && f.privateTeams === "namespace" && f.privateTeamsAttested ? { private_teams_attested: true } : {}),
  };
  return Object.keys(options).length ? { kind_options: options } : {};
}

/** A slack add's `kind_options`: the author tags chosen and the private channels' access,
 *  with the audience statement for namespace access; none for public channels and the
 *  kind's default tags. */
function slackKindOptions(f: SourceForm): { kind_options?: KnowledgeSourceKindOptions } {
  const options: KnowledgeSourceKindOptions = {
    ...authorTagsBody(f.authorTags).kind_options,
    ...(f.privateChannels ? { private_channels: { access: f.privateChannels } } : {}),
    ...(f.privateChannels === "namespace" && f.audienceAttested ? { audience_attested: true } : {}),
  };
  return Object.keys(options).length ? { kind_options: options } : {};
}

export function sourceAddBody(org: string, namespace: string, f: SourceForm, dryRun: boolean) {
  // Only attendees takes none of the controls that need the copies in the namespace.
  const retention = attendeesOnly(f) ? null : addRetention(f);
  // A slack source: its channels as items, the bare token, the window and the person's
  // statement; the contact is the form's alone.
  if (f.kind === "slack")
    return {
      org,
      namespace,
      name: normalisedName(f.name),
      kind: f.kind,
      items: [
        ...slackChannelIds(f.channels, f.privateChannels !== "").map((id) => ({ type: "channel", id })),
        ...(f.follow ? [followItem(f.followInclude, f.followExclude)] : []),
        ...(f.propose ? [proposeItem(f.proposeInclude, f.proposeExclude)] : []),
      ],
      credential: f.credential.trim(),
      backfill_days: Number(f.backfillDays.trim()),
      members_notified: f.membersNotified,
      ...addMiningBody(f),
      ...(f.repo ? { repo: f.repo } : {}),
      ...slackKindOptions(f),
      ...tierFields(f),
      ...duplicateReason(f),
      dry_run: dryRun,
    };
  return {
    org,
    namespace,
    name: normalisedName(f.name),
    kind: f.kind,
    ...(f.kind === "github"
      ? { items: githubItems(f) }
      : linearTeams(f)
        ? { items: linearItems(f) }
        : notionWorkspace(f)
          ? { items: [{ type: "workspace" }, ...notionExclusions(f.excludedDataSources, f.excludedCreators)] }
          : f.inputMode === "links" && f.kind !== "recording"
            ? {
                links: sourceLinks(f.links),
                ...(f.kind === "gdrive" ? { include: parseFileTypes(f.fileTypes).include } : {}),
              }
            : { config: sentConfig(f) }),
    ...(f.credentialMode === "connected"
      ? { credential_mode: "connected" as const }
      : // A source never mined sends no switch; no repository is the default.
        {
          credential: sourceCredential(f),
          ...addMiningBody(f),
          ...(f.repo ? { repo: f.repo } : {}),
          ...addKindOptions(f),
          ...(retention ? { retention } : {}),
          ...duplicateReason(f),
          // Namespace is the add's default, so it is never sent: an older server would name
          // the key in `ignored_args` of an add it stored as asked. A recording source's
          // readers follow its audience, which the server reads `access` from.
          ...(f.kind !== "recording" && f.access && f.access !== "namespace" ? { access: f.access } : {}),
        }),
    ...(f.kind === "recording" && !attendeesOnly(f) ? { recording_links: f.recordingLinks } : {}),
    ...tierFields(f),
    dry_run: dryRun,
  };
}

/** The config an add sends: a recording source read by scope carries the person's
 *  statement once its box is ticked, which `sourceConfig` never holds. */
function sentConfig(f: SourceForm): Record<string, unknown> {
  const config = sourceConfig(f);
  return f.kind === "recording" && f.participantsNotified && f.recordingScope !== "ids"
    ? { ...config, participants_notified: true }
    : config;
}

/** The reason a shared add sends for keeping the source beside another registration of
 *  its upstream: none while the field is empty. */
function duplicateReason(f: Pick<SourceForm, "duplicateReason">): { duplicate_reason?: string } {
  const reason = f.duplicateReason.trim();
  return reason ? { duplicate_reason: reason } : {};
}

/** The tier an add sends: none for the deployment's, and the reason only with a tier. */
function tierFields(f: Pick<SourceForm, "tier" | "tierReason">): { tier?: string; tier_override_reason?: string } {
  if (!sentTier(f.tier)) return {};
  const reason = f.tierReason.trim();
  return { tier: f.tier, ...(reason ? { tier_override_reason: reason } : {}) };
}

/** A fingerprint of everything the check read: Add stays off until the form it would
 *  send is the one that passed. */
export function sourceFormFingerprint(f: SourceForm): string {
  // Neither the statement, the links switch, the source's options nor the reason for
  // keeping it beside another registration are what was checked: changing them keeps the
  // check. A slack source's private access is: the check reads other scopes and channels
  // for it, and its notice names who finds the copies. So is a tracker source's: who reads
  // the copies, which the check answers, follows from it. The Who reads pick is made from
  // the check's own offers: a pick keeps the check, with the mining switch a per-item pick
  // of a rolling source leaves out of the add (`addedNotMined`).
  const {
    members_notified: _,
    recording_links: __,
    kind_options: ___,
    duplicate_reason: _____,
    ...checked
  } = sourceAddBody("", "", { ...f, access: "" }, true) as Record<string, unknown>;
  if (checked.config && typeof checked.config === "object") {
    // A recording source's statement is not what was checked either.
    const { participants_notified: ____, ...config } = checked.config as Record<string, unknown>;
    checked.config = config;
  }
  if (f.kind === "slack") return JSON.stringify({ ...checked, private_channels: f.privateChannels });
  return JSON.stringify(linearTeams(f) ? { ...checked, private_teams: f.privateTeams } : checked);
}

/** `next` with every person's statement cleared when what its notice describes may have
 *  changed: a slack source's (`slackFormChange`), and a recording source's when anything
 *  the check reads moved the fingerprint (its scope, people, window, audience and groups,
 *  and its name, credential or retention too), which the statement never does. */
export function noticeFormChange(prev: SourceForm, next: SourceForm): SourceForm {
  const after = slackFormChange(prev, next);
  if (after.participantsNotified && sourceFormFingerprint(prev) !== sourceFormFingerprint(next))
    return { ...after, participantsNotified: false };
  return after;
}

/** `next` with the members' statement cleared when what it was given for changed: the
 *  channels, the window, the credential or the contact the notice carries. */
export function slackFormChange(prev: SourceForm, next: SourceForm): SourceForm {
  const moved = sourceFormFingerprint(prev) !== sourceFormFingerprint(next) || prev.contact !== next.contact;
  return moved && next.membersNotified ? { ...next, membersNotified: false } : next;
}

/** Channels by name for a sentence: "#design", "#design and #eng", "#design, #eng and
 *  #ops", and from four on "#design, #eng and 2 more channels". A channel with no name
 *  yet is its id. */
export function channelPhrase(names: readonly string[]): string {
  const shown = names.map((n) => (/^C[A-Z0-9]+$/.test(n) || n.startsWith("#") ? n : `#${n}`));
  if (shown.length <= 1) return shown[0] ?? "";
  if (shown.length <= 3) return `${shown.slice(0, -1).join(", ")} and ${shown[shown.length - 1]}`;
  return `${shown[0]}, ${shown[1]} and ${shown.length - 2} more channels`;
}

/** The read window in words. */
export function windowPhrase(days: number): string {
  if (days === 0) return "from now on";
  return days === 1
    ? "including threads started in the last day"
    : `including threads started in the last ${days} days`;
}

/** The members' statement as its checkbox says it. */
export function attestationLabel(names: readonly string[], days: number, again = false): string {
  const these = names.length === 1 ? "this channel" : "these channels";
  return `I've told the members of ${channelPhrase(names)} that Loom reads ${these}${again ? " again" : ""}${days ? ", " : " "}${windowPhrase(days)}`;
}

/** The notice to post, with the contact the form holds appended; the contact is never sent. */
export function noticeWithContact(notice: string, contact: string): string {
  const to = contact.trim();
  return to ? `${notice} You can also write to ${to}.` : notice;
}

/** A channel's status in short words (the server's `_STATUS_WORDS`). */
export const CHANNEL_SHORT: Record<string, string> = {
  ok: "readable",
  channel_private: "private",
  channel_external: "shared with another organisation",
  archived: "archived",
  not_in_channel: "the app is not in it",
  channel_not_found: "deleted in Slack",
  mining_pending_notice: "waiting for the mining notice",
};

/** A channel as a line names it: "#design", else its id. */
export function channelName(c: Pick<KnowledgeSourceChannel, "id" | "name">): string {
  return c.name ? `#${c.name}` : c.id;
}

/** A channel with its id: "#design (C0123ABCD)", or the id alone before it has a name. */
export function channelLabel(c: Pick<KnowledgeSourceChannel, "id" | "name">): string {
  return c.name ? `#${c.name} (${c.id})` : c.id;
}

/** What a private channel's listing state (`listing_state`) and the read of its members
 *  (`acl_state`) say, in words: `stale` also stands for a source whose first listing has
 *  not completed, and `unknown` for a state the server could not read, as `evidenceWords`
 *  words them. */
export const CONTAINER_STATE_WORDS: Readonly<Record<string, string>> = {
  fresh: "Access list current",
  stale:
    "Access list not current or not listed yet: nobody is admitted to these copies until a sync completes their listing",
  unknown: "Access list state could not be read. Open the source again in a moment.",
  ok: "Members read",
  unread: "Members could not be read: nobody is admitted to these copies",
  members_over_limit: "More members than the access-list limit: nobody is admitted to these copies",
};

/** A listing or members read state in words; a code this build does not know shows as it
 *  is. */
export function containerStateWords(code: string): string {
  return CONTAINER_STATE_WORDS[code] ?? code;
}

/** A refused slack check or add, one line per failure: each channel the server named,
 *  else the token's refusal by its reason. Null for an error that is not a slack refusal's
 *  shape, which the caller words as any other. */
export function slackRefusalLines(error: unknown): string[] | null {
  if (!error || typeof error !== "object" || !("detail" in error)) return null;
  const detail = (error as { detail: Record<string, unknown> }).detail ?? {};
  const bot = typeof detail.bot_name === "string" ? detail.bot_name : "";
  const channels = Array.isArray(detail.channels) ? detail.channels : [];
  if (channels.length > 0)
    return channels.map((raw) => {
      const c = (raw ?? {}) as Record<string, unknown>;
      const id = String(c.id ?? "");
      const label = typeof c.name === "string" && c.name ? `#${c.name}` : id;
      switch (c.reason ?? c.status) {
        case "not_in_channel":
          return bot
            ? `The app is not in ${label}. Invite it with /invite @${bot}, then check again.`
            : `Invite the app to ${label}, then check again.`;
        case "channel_private":
          return `${label} is private. Loom reads public channels only.`;
        case "channel_external":
          return `${label} is shared with another organisation. Loom does not read shared channels.`;
        case "channel_not_found":
          return `${id} is not a channel of this workspace.`;
        case "archived":
          return `${label} is archived. There is nothing new to read.`;
        default:
          return `${label}: ${String(c.reason ?? c.status ?? "")}`;
      }
    });
  const scope = typeof detail.scope === "string" ? detail.scope : "";
  switch (detail.reason) {
    case "scope_refused":
      return [`This token can read or change more than Loom allows (${scope}). Create a token without that scope.`];
    case "scope_missing":
      return [`This token lacks ${scope}. Add it to the app and reinstall it.`];
    case "scopes_unknown":
      return ["Slack did not say which scopes this token holds, so Loom cannot accept it."];
    case "org_install":
      return ["The app is installed for a whole Enterprise org. Install it in one workspace."];
    case "rotating_token":
      return ["Token rotation is on for this app. Turn it off, reinstall, and paste the new xoxb- token."];
    case "not_a_bot_token":
      return ["Paste the app's bot token: it starts with xoxb-."];
    case "other_workspace":
      return ["This token belongs to another Slack workspace than the source's."];
    case "rate_limited": {
      const wait = Number(detail.retry_after_s);
      return [`Slack limited the requests. Check again ${wait > 0 ? `in ${wait} s` : "in a minute"}.`];
    }
    default:
      return null;
  }
}

/** What a token without the scopes that name people cannot do; "" when it has them. */
export function missingScopeLine(probe: Pick<KnowledgeSourceProbe, "participants" | "missing_scope">): string {
  if (probe.participants !== "unavailable") return "";
  if (probe.missing_scope === "users:read")
    return "Without users:read, threads show member IDs instead of names, and people cannot be found by name or email.";
  if (probe.missing_scope === "users:read.email")
    return "Without users:read.email, people cannot be found by email address.";
  if (probe.missing_scope?.startsWith("meeting:"))
    return `Without ${probe.missing_scope}, meetings are stored with no participants.`;
  return "";
}

/** What a recording source's credential cannot do for the options it was given, a line
 *  for each `missing_scopes` entry; [] when it serves them all. With `transcribe` on, a
 *  meeting with no transcript may still be copied from its audio. */
export function missingScopesLines(
  source: { missing_scopes?: KnowledgeSourceMissingScope[] },
  transcribe = false,
): string[] {
  const unless = transcribe ? ", unless transcription from audio is on" : "";
  return (source.missing_scopes ?? []).map((m) =>
    m.feature === "meeting_transcripts"
      ? `Without ${m.scope}, meetings with no cloud recording are not copied${unless} (counted as no transcript yet).`
      : `Without ${m.scope}, meeting summaries are not read.`,
  );
}

/** A line of a transcription projection, and whether the dashboard shows it as a warning. */
export interface TranscriptionLine {
  text: string;
  warning: boolean;
}

// The projection's figures as the CLI prints them, whatever the browser's locale, so both
// say the same sentences.
const _hoursFmt = new Intl.NumberFormat("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const _costFmt = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const _countFmt = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const projectedHours = (h: number) => `${_hoursFmt.format(h)} h`;
const projectedDays = (n: number) => `${_countFmt.format(n)} ${n === 1 ? "day" : "days"}`;
// The CLI's `_REMOTE_SHARE`: what a cost clause adds when a local transcriber takes some of
// the hours, which cost nothing.
const REMOTE_SHARE = " for the hours the remote transcriber takes";
// The CLI's `_cost`: of a projection some of whose hours a local transcriber takes, the
// clause says it prices only the rest.
const projectedCost = (usd: number | null, t: KnowledgeSourceTranscription) =>
  usd == null ? "" : `, about $${_costFmt.format(usd)}${t.partly_local ? REMOTE_SHARE : ""}`;

/** What a transcription projection says, the CLI's sentences (`_projection_lines`): the
 *  hours a window transcribes against the namespace's daily quota (for a Drive source that
 *  transcribes each file once, that it does), the first sync's (Drive) or backfill's
 *  (recording) hours, days and cost (of the hours the remote transcriber takes, said so
 *  when a local one takes the rest: `partly_local`), a warning in that line at a daily
 *  quota of 0, which transcribes nothing, and a warning when the quota does not cover a
 *  window. In place of them one warning when no transcriber takes the media (`none`), or
 *  not every process transcribes it yet (`none` with `untranscribed` empty), or when a
 *  remote one with no price takes some of it and the answer, a previous build's, has no
 *  `untranscribed`; before them one for each reason a kind no file of which is transcribed
 *  is named for (`untranscribed`), and one when a remote transcriber with no price takes
 *  some files though no kind is named for it, these alone when no file was counted
 *  (`files_counted`). With no file counted at a daily quota of 0, a warning that nothing
 *  is transcribed stands in place of the hours, after those. "At least" in place of
 *  "about" for a floor (`cut`), "about" for an estimate (`estimated`), else "at most" for
 *  a recording source that keeps the store's own meeting transcripts, with a line saying
 *  why. With none, the one line saying it could not be read (`unread`), else []. */
export function transcriptionLines(
  t: KnowledgeSourceTranscription | null | undefined,
  unread = false,
): TranscriptionLine[] {
  if (unread)
    return [
      {
        text: "The audio and video this source transcribes could not be counted just now; a later dry run or check counts them.",
        warning: false,
      },
    ];
  if (!t) return [];
  const recording = t.backfill_days != null;
  if (t.route === "none") {
    // Every kind is named when no route takes it.
    if (t.untranscribed?.length === 0) return [ROLLOUT];
    const item = recording ? "meeting without a transcript" : "audio or video file";
    return [
      {
        text:
          `No transcriber serves audio or video on this deployment, so nothing is transcribed: each ${item} is ` +
          "counted no_extractor. An operator enables one (the chart's transcriber.enabled, or audio and video " +
          "routes in document_extractors_json).",
        warning: true,
      },
    ];
  }
  // A previous build's hours count the files it never transcribes.
  if (t.route === "unpriced" && t.untranscribed === undefined) return [UNPRICED];
  const warnings = untranscribedLines(t);
  const noQuota = t.backfill_days_at_quota == null;
  // A connected source's answer counts no file: a warning stands in place of the hours.
  if (!t.files_counted && (warnings.length || noQuota))
    return noQuota
      ? [
          ...warnings,
          {
            text: "This namespace's daily quota is 0, so it transcribes nothing until knowledge_stt_daily_audio_seconds is raised.",
            warning: true,
          },
        ]
      : warnings;
  const about = t.cut ? "at least" : t.meeting_transcripts && !t.estimated ? "at most" : "about";
  const window = projectedDays(t.window_days ?? 0);
  const quota = `this namespace transcribes up to ${projectedHours(t.daily_quota_hours)} a day.`;
  const lines: TranscriptionLine[] = [
    ...warnings,
    {
      text:
        t.audio_hours_per_window == null
          ? `Each audio or video file is transcribed once, as it is new or changed; ${quota}`
          : `${sentenceCase(about)} ${projectedHours(t.audio_hours_per_window)} of audio to transcribe every ` +
            `${window}${projectedCost(t.cost_usd_per_window, t)}; ${quota}`,
      warning: false,
    },
  ];
  const hours = `${about} ${projectedHours(t.backfill_hours)} of audio`;
  const first =
    t.backfill_days != null
      ? `First backfill: ${hours} over the last ${projectedDays(t.backfill_days)}`
      : `First sync: ${hours}`;
  const cost = projectedCost(t.backfill_cost_usd, t);
  lines.push({
    text:
      t.backfill_days_at_quota == null
        ? `${first}${cost}, and this namespace transcribes nothing until knowledge_stt_daily_audio_seconds is raised.`
        : `${first}, about ${projectedDays(t.backfill_days_at_quota)} at the daily quota${cost}.`,
    warning: t.backfill_days_at_quota == null,
  });
  if (t.meeting_transcripts)
    lines.push({
      text:
        "These hours count meetings without a transcript file; one the store has a meeting transcript for is " +
        "written from it and not transcribed (transcripts: all).",
      warning: false,
    });
  if (!t.fits)
    lines.push({
      text:
        `That is more than the daily quota transcribes in ${window} (knowledge_stt_daily_audio_seconds): ` +
        (recording
          ? "meetings wait longer and longer for a transcript."
          : "copies expire before they are transcribed again."),
      warning: true,
    });
  if (t.route === "unread")
    lines.push({ text: "The transcriber could not be read just now, so its cost is not known.", warning: false });
  return lines;
}

// The CLI's `_UNPRICED`: the files a remote route with no price takes are not transcribed.
const UNPRICED: TranscriptionLine = {
  text:
    "The remote transcriber has no price (knowledge_stt_price_per_minute_usd), so the files routed to it are " +
    "not transcribed: each of their jobs ends stt_unpriced. A platform admin sets the price.",
  warning: true,
};

// The CLI's `_ROLLOUT`: on route `none` before every process transcribes a source's media,
// when the answer names no kind: it reads no route then, so a kind no route takes is named
// only once every process does.
const ROLLOUT: TranscriptionLine = {
  text:
    "Not every Loom process on this deployment transcribes a source's audio and video yet, so nothing is " +
    "transcribed for now; a later dry run or check names any kind no transcriber takes.",
  warning: true,
};

// Each kind no file of which is transcribed, by why (`untranscribed`), as the CLI words it.
const UNTRANSCRIBED: Record<KnowledgeSourceUntranscribed["reason"], (kinds: string) => string> = {
  no_route: (kinds) =>
    `${kinds} files are not transcribed: no transcriber on this deployment takes them, so each is counted ` +
    "no_extractor. An operator adds a route for them (document_extractors_json).",
  unpriced: (kinds) =>
    `${kinds} files are not transcribed: the remote transcriber that takes them has no price ` +
    "(knowledge_stt_price_per_minute_usd), so each of their jobs ends stt_unpriced. A platform admin sets the price.",
};

/** The warnings of a projection whose route is not `none` for the media it does not
 *  transcribe (the CLI's `_untranscribed_lines`): one for each reason `untranscribed`
 *  names kinds for, then `UNPRICED` when the route is `unpriced` and no kind is named
 *  `unpriced`. */
function untranscribedLines(t: KnowledgeSourceTranscription): TranscriptionLine[] {
  const named = t.untranscribed ?? [];
  const lines: TranscriptionLine[] = [];
  for (const reason of ["no_route", "unpriced"] as const) {
    const kinds = named
      .filter((u) => u.reason === reason)
      .map((u) => u.kind)
      .sort();
    if (kinds.length) lines.push({ text: UNTRANSCRIBED[reason](sentenceCase(kinds.join(" and "))), warning: true });
  }
  if (t.route === "unpriced" && !named.some((u) => u.reason === "unpriced")) lines.push(UNPRICED);
  return lines;
}

/** A slack source's channel items as the list answered them; from its items, with no
 *  name and status `ok`, when the answer carries none. The channels its follow item found
 *  are left out: Remove and Read again do not apply to them. */
export function slackChannelsOf(source: Pick<KnowledgeSource, "channels" | "items">): KnowledgeSourceChannel[] {
  if (source.channels?.length) return source.channels.filter((c) => !c.follow);
  return (source.items ?? [])
    .filter((item) => item.type === "channel")
    .map((item) => ({
      id: String(item.id ?? ""),
      name: "",
      status: "ok",
      read_from: String(item.read_from ?? ""),
    }));
}

/** A slack source's row: how many channel items it reads. */
export function slackRowLine(source: Pick<KnowledgeSource, "channels" | "items">): string {
  const n = slackChannelsOf(source).length;
  return n === 1 ? "1 channel" : `${n} channels`;
}

/** What a channel's status means for its threads, worded for what is true while the
 *  removal runs (a turn removes up to 500 threads, and a held thread waits for its hold's
 *  end); "" for `ok`. A status of a later build is named as it is. */
export function channelStatusWords(status: string, name: string): string {
  const c = name.startsWith("#") || /^C[A-Z0-9]+$/.test(name) ? name : `#${name}`;
  switch (status) {
    case "ok":
      return "";
    case "channel_private":
      return `${c} became private. Loom removes the threads it read from it and reads it no more.`;
    case "channel_external":
      return `${c} is now shared with another organisation. Loom removes the threads it read from it and reads it no more.`;
    case "archived":
      return `${c} is archived. Its threads stay, and nothing new is read.`;
    case "not_in_channel":
      return `The app was removed from ${c}. Nothing was deleted. Invite it back, then read the channel again.`;
    case "channel_not_found":
      return `${c} was deleted in Slack. Loom removes the threads it read from it.`;
    case MINING_PENDING_NOTICE:
      return `${c} is read, and none of its threads is mined until an admin confirms the notice that says a model reads it.`;
    default:
      return `${c}: ${status}`;
  }
}

/** Whether Read again serves a channel: one that became private or shared, or that the
 *  app left. Not an archived one, which the server refuses, nor a deleted one, which has
 *  nothing to read and is removed from the source instead. */
export function canReadAgain(status: string): boolean {
  return ["channel_private", "channel_external", "not_in_channel"].includes(status);
}

/** Past this a Slack source is behind Slack's deletions and edits (`LoomSlackFollowBehind`). */
export const SLACK_BEHIND_MS = 26 * 3600 * 1000;

/** How far a Slack source follows Slack's deletions and edits: the older of its walk's and
 *  its recent reply round's times, a warning past `SLACK_BEHIND_MS`; null while either is
 *  empty. */
export function slackFollowLine(
  sync: Pick<KnowledgeSourceSync, "slack_changes_reflected_at" | "slack_reply_edits_reflected_at">,
  now: number = Date.now(),
): { text: string; behind: boolean } | null {
  const times = [sync.slack_changes_reflected_at, sync.slack_reply_edits_reflected_at];
  const parsed = times.map((t) => ({ t: t ?? "", at: parseChTime(t) }));
  if (parsed.some((p) => !p.at)) return null;
  const oldest = parsed.reduce((a, b) => (b.at!.getTime() < a.at!.getTime() ? b : a));
  const when = listTimeTitle(oldest.t);
  if (now - oldest.at!.getTime() > SLACK_BEHIND_MS)
    return { text: `Behind: messages deleted or edited in Slack since ${when} may still show in Loom.`, behind: true };
  return { text: `Messages deleted or edited in Slack are reflected up to ${when}.`, behind: false };
}

// One formatter for every rate the dashboard prints: two significant digits, so a
// documented 50 a minute reads 0.83, not 0.8333333333333334.
const RPS = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 2 });

/** A rate in requests a second, as every surface prints it. */
export function rpsWords(n: number): string {
  return `${RPS.format(n)} req/s`;
}

// The server's bounds on a declared rate (`rate_budget.RPS_MIN`, `RPS_MAX`), which also
// caps a burst.
const RPS_MIN = 0.01;
const RPS_MAX = 10_000;
// The longest the requests of a declared rate hold its budget back
// (`rate_budget.HOLD_MAX_S`): a burst is at most this many seconds of requests at the
// lowest rate it shapes.
const HOLD_MAX_S = 100;

/** The declared rate's field, in both forms that set it. An assigned source's worker sends
 *  its requests itself, outside Loom's budget, so its form says the rate is only stored. */
export const RATE_WORDS = {
  label: "Declared rate (requests a second)",
  hint: "For each kind of request the source sends. Empty: each runs at the upstream's documented rate.",
  assignedHint:
    "Stored with the source and shown in its details. Its worker sends its own requests, which this rate does not pace.",
  wrong: "A rate of at least 0.01 and at most 10,000.",
} as const;

/** A declared rate as a field holds it: null for an empty field, NaN for one that is no
 *  rate the server takes (0.01 to 10,000; a burst at least 1). */
export function rpsOf(text: string, least = RPS_MIN): number | null {
  const t = text.trim();
  if (!t) return null;
  const n = Number(t);
  return Number.isFinite(n) && n >= least && n <= RPS_MAX ? n : Number.NaN;
}

/** The largest burst the declared `rates` take, as the server bounds it
 *  (`rate_budget.burst_max`, rounded to a millionth); 0 for none. */
export function burstMax(rates: readonly number[]): number {
  return rates.length ? Math.round(HOLD_MAX_S * Math.min(...rates) * 1e6) / 1e6 : 0;
}

// A bound to a millionth, as the server computes it: fewer digits could show one it refuses.
const bound = (n: number) => n.toLocaleString("en-US", { maximumFractionDigits: 6 });

/** Why a burst of `cap` at most is all its rate takes, as a burst field shows it. */
export function burstLong(cap: number): string {
  return `At most ${bound(cap)} at this rate, so a later change of the rate waits ${HOLD_MAX_S} seconds at most.`;
}

/** Why a stored burst of `burst` needs a higher rate, as a rate field that keeps the burst
 *  shows it. */
export function rateLowForBurst(burst: number): string {
  return `At least ${bound(burst / HOLD_MAX_S)} with the stored burst of ${bound(burst)}, so a later change of the rate waits ${HOLD_MAX_S} seconds at most.`;
}

/** A source's budget as its Rate column shows it: `lead` before a time the column draws
 *  as a list time, else `text`, with a tip that names its limit. "—" with no rate
 *  recorded. The limit is an admin's declared rate or the upstream's documented one, which
 *  the budget does not tell apart, so the tip calls it neither. */
export function rateWords(rate: KnowledgeSourceRate | null | undefined): {
  text: string;
  lead?: string;
  time?: string;
  tip: string;
} {
  if (!rate || rate.state === "unknown") return { text: "—", tip: "" };
  const declared = rate.declared_rps;
  const tip = [
    declared !== null ? `Limit ${rpsWords(declared)}` : "No declared or documented limit",
    rate.learned_rps !== null ? `learned ${rpsWords(rate.learned_rps)} from rate limits` : "",
    rate.rate_rps !== null ? `now ${rpsWords(rate.rate_rps)}` : "",
  ]
    .filter(Boolean)
    .join("; ");
  if (rate.state === "paused" && parseChTime(rate.paused_until))
    return {
      text: `Paused until ${listTimeTitle(rate.paused_until)}`,
      lead: "Paused until",
      time: rate.paused_until,
      tip,
    };
  if (rate.state === "throttled") return { text: `Throttled · ${rate.rate_limited_24h} in 24 h`, tip };
  const known = rate.learned_rps ?? declared;
  if (known !== null) return { text: rpsWords(known), tip };
  if (rate.rate_rps !== null) return { text: `${rpsWords(rate.rate_rps)} (not declared)`, tip };
  return { text: "—", tip };
}

/** When a rate-limited source's next request goes out; "" unless that is ahead. */
export function rateLimitLine(
  sync: Pick<KnowledgeSourceSync, "status" | "paused_until">,
  now: number = Date.now(),
): string {
  const until = parseChTime(sync.paused_until);
  if (sync.status !== "rate_limited" || !until || until.getTime() <= now) return "";
  return `Rate limited; continues at ${listTimeTitle(sync.paused_until)} (${relativeTime(sync.paused_until)}).`;
}

/** Whether a Slack source's row shows its raw error: not the one a channel the app left
 *  failed the turn with (`not_in_channel: #design`), which the row's channel line already
 *  says. Any other error is shown. */
export function slackErrorShown(
  sync: Pick<KnowledgeSourceSync, "error">,
  channels: readonly Pick<KnowledgeSourceChannel, "id" | "name" | "status">[],
): boolean {
  return !channels.some((c) => c.status === "not_in_channel" && sync.error === `not_in_channel: #${c.name || c.id}`);
}

/** The words a source form shows for each field it sends that an older server may not
 *  apply. */
export const SOURCE_FIELD_LABELS: Readonly<Record<string, string>> = {
  repo: "the repository",
  members_notified: "the statement that members were told",
  recording_links: "recording links",
  retention: "retention",
  optout_reaction: "the opt-out reaction",
  read_again: "reading the channel again",
  add_links: "the links to add",
  remove_items: "the items to remove",
  mine_decisions: MINE_DECISIONS_LABEL,
  mining: "the decision mining options",
  backfill_days: "the days of earlier threads to read",
  include: "the file types to pull",
  kind_options: "the source's options",
  secret_policy: "the secret policy",
  secret_allow_patterns: "the allow patterns",
  exclude_authors: "the authors to leave out",
  recheck_after_s: "the recheck age",
  tier: "the environment tier",
  tier_override_reason: "the tier override reason",
  unfurl: "the unfurl setting",
  disclosure: "the disclosure setting",
  duplicate_reason: "the reason for keeping both",
  access: "the Who reads choice",
  collection_wide_ack: "the acknowledgement",
};

/** The `exclude_authors` entry that leaves posts whose metadata event type is `loom_answer`
 *  out of a chat source. */
export const ANSWER_APP_AUTHOR = "answer_app";

/** The `exclude_authors` a chat source's form sends: the `loom_answer` entry when `app` is
 *  on, then each member or bot id typed one per line, blank lines and repeats dropped. */
export function excludedAuthors(app: boolean, ids: string): string[] {
  const typed = nonBlankLines(ids).filter((id) => id !== ANSWER_APP_AUTHOR);
  return [...new Set([...(app ? [ANSWER_APP_AUTHOR] : []), ...typed])];
}

/** A source's recheck age, as its place's administrator sets it on the Access section. */
export const RECHECK_LABEL = "Recheck after (minutes)";
export const RECHECK_HINT =
  "Once a copy's access list is older than this, Loom asks the source whether the reader may still open it before showing it, and holds it back when the source does not answer. 0 turns rechecks off. Two reads never get an answer, so past this age their copies are held back until the next sync reads the lists again: any read made for an audience, even one that is only the person an agent reads as, and a read of a connected account's copies by anyone but its owner. A copy Loom cannot read live is held back past this age too.";
export const SAVE_RECHECK = "Save recheck age";
export const RECHECK_SAVED = "Recheck age saved.";

/** The secret policies a namespace admin picks from, in the order the dialog lists them. */
export const SECRET_POLICY_OPTIONS = [
  { value: "", label: "Deployment default", hint: "The policy the deployment sets for every source." },
  { value: "redact", label: "Mask", hint: "The value is replaced with [secret removed: kind]." },
  {
    value: "hold",
    label: "Hold apart",
    hint: "The value is kept sealed apart behind a placeholder, out of search and fetch.",
  },
  { value: "refuse", label: "Refuse the document", hint: "A document that holds one is not stored." },
] as const;

/** A textarea's lines, each trimmed, blank lines dropped. */
export function nonBlankLines(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

/** The next step after an add stored without the field: the source exists, so adding it
 *  again answers 409. A field no dashboard control sets on every source that exists (the
 *  repository, the members' statement, the mining switch, the days of earlier threads, the
 *  file types) has none: its line ends at what the source lacks. */
export const SOURCE_FIELD_THEN: Readonly<Partial<Record<string, string>>> = {
  recording_links: "Turn recording links on once every replica runs this build.",
  retention: "Open Privacy and retention… after the upgrade.",
  kind_options: "Set the source's options in Edit items after the upgrade.",
  access:
    "It is read by the whole collection: remove it with its documents, then add it again once every replica runs this build.",
  collection_wide_ack: "Renew its acknowledgement on the source card once every replica runs this build.",
};

/** The keys every add carries, which any server reads: where the source goes, its name and
 *  kind, how it reads (a credential or the person's connection), what it reads, and
 *  whether the add is a check. */
const SOURCE_ADD_FRAME: ReadonlySet<string> = new Set([
  "org",
  "namespace",
  "name",
  "kind",
  "credential",
  "credential_mode",
  "items",
  "links",
  "config",
  "dry_run",
]);

/** The fields of an add that an older server may store the source without: every field of
 *  the body `sourceAddBody` builds beside its frame. Recording links sent off are not
 *  counted: off is the server's default, so the source stands as asked without them. */
export function sourceAddSent(f: SourceForm): string[] {
  const body: Record<string, unknown> = sourceAddBody("", "", f, false);
  return Object.keys(body).filter((k) => !SOURCE_ADD_FRAME.has(k) && !(k === "recording_links" && body[k] === false));
}

/** The add form's Recording links switch: its label and its help. */
export const RECORDING_LINKS_LABEL = "Recording links";
export const RECORDING_LINKS_HELP =
  "Citations carry each meeting's Zoom share link with no passcode, which agents may paste. Zoom's sharing settings decide who can open it. People outside your Zoom account may be asked for the recording's passcode. The link opens the recording at its start.";

/** A Zoom transcript's row and turn list when its source's recording links are off. */
export const RECORDING_LINKS_OFF = "No link: recording links are off for this source";

/** Under a Zoom recording's link. */
export const ZOOM_PASSCODE_LINE = "People outside the host's Zoom account may be asked for the recording's passcode.";

/** The line a recording source whose credential cannot read participants shows, naming
 *  the scope to add. */
export function participantsUnavailableLine(scope: string): string {
  return `Participants: unavailable. Add the scope ${scope || "meeting:read:list_past_participants:admin"} to the Zoom app and rotate the credential.`;
}

/** Whether a source's meeting and chat documents get turn maps, as the server's
 *  `turn_mapped` decides: a Zoom recording source's transcripts, a Drive source's Meet
 *  exports, a Slack source's threads and a Notion source's meeting pages. A recording
 *  source of a removed provider keeps transcripts that never get one. */
export function turnMapped(source: Pick<KnowledgeSource, "kind" | "config">): boolean {
  if (source.kind === "recording") return source.config.provider === "zoom";
  return source.kind === "gdrive" || source.kind === "slack" || source.kind === "notion";
}

/** The "Turn times" line of a source's details: how many of its transcripts (or chats)
 *  place each turn in time, from `time_precision_counts`; that they were not counted
 *  where the server withholds them from a turn-mapped source (`withheld`). "" when the
 *  source has none. */
export function turnTimesLine(kind: string, counts: Record<string, number> | undefined, withheld = false): string {
  const n = (key: string) => Math.max(0, Math.trunc(Number(counts?.[key]) || 0));
  const [turn, marker, section, pending] = [n("turn"), n("marker"), n("section"), n("pending")];
  const total = turn + marker + section + pending;
  if (!total && withheld) return "Not counted: your labels may hide documents of this namespace.";
  if (!total) return "";
  const count = (value: number) => value.toLocaleString("en-US");
  if (kind === "gdrive") {
    const line = [
      `${count(marker)} Meet ${marker === 1 ? "transcript has its" : "transcripts have their"} time markers.`,
    ];
    if (pending) line.push(`${count(pending)} ${pending === 1 ? "is" : "are"} still being read.`);
    if (section) line.push(`${count(section)} ${section === 1 ? "has" : "have"} none Loom can read.`);
    return line.join(" ");
  }
  if (kind === "slack") {
    return `${count(turn)} of ${count(total)} ${total === 1 ? "conversation has" : "conversations have"} per-message times.`;
  }
  const line = `${count(turn)} of ${count(total)} ${total === 1 ? "transcript has" : "transcripts have"} per-turn times.`;
  const rest = [
    pending ? `${count(pending)} ${pending === 1 ? "is" : "are"} being read again` : "",
    section
      ? `${count(section)} ${section === 1 ? "has only its" : "have only their"} 5-minute section: Zoom no longer has ${section === 1 ? "it or it" : "them or they"} could not be read`
      : "",
  ].filter(Boolean);
  return rest.length ? `${line} ${rest.join("; ")}.` : line;
}

/** Under the members' checkbox, until it is ticked. */
export const TICK_ONCE_POSTED = "Tick this box once the notice is posted in each channel.";

/** The members' checkbox's help. */
export const ATTESTATION_HELP =
  "Check first: Loom confirms each channel is public and has the app. Then post the notice in each channel and tick this box. Loom records your name and the time.";

/** A retirement that keeps a namespace source's documents (`removedForGoodMessage` words
 *  one that removes them). Mirrored counts are withheld. */
export function retiredMessage(
  name: string,
  /** Null when the answer withholds its counts. */
  pending: number | null,
  enabled: boolean,
  access: KnowledgeSource["access"],
  assigned = false,
): string {
  // An assigned source's removal retires its copies in the request; what its bound
  // leaves, the retirement worker finishes.
  if (assigned && pending === null) return `Retired ${name}; its copies are being removed`;
  if (assigned)
    return pending === 0
      ? `Retired ${name}; its copies are removed`
      : `Retired ${name}; ${pending === 1 ? "1 copy is" : `${pending} copies are`} still being removed`;
  if (access === "mirrored")
    return enabled
      ? `Retired ${name}; its mirrored copies are queued for retirement over the next sync passes`
      : `Retired ${name}; its mirrored copies are queued for retirement once sync is on for this deployment`;
  if (access !== "namespace")
    return `Retired ${name}; its stored access mode decides whether imported copies are retired`;
  return `Retired ${name}; its documents stay`;
}

/** "40 documents" / "1000+ documents". */
export function probeCount(p: KnowledgeSourceProbe): string {
  return `${p.documents}${p.more ? "+" : ""} ${p.documents === 1 && !p.more ? "document" : "documents"}`;
}

/** What a probe reaches, after `subject` ("Reachable: it"): what it lists, or for a source
 *  read by scope the people it reads, then what the newest month of the first of them
 *  lists, so one person's month never reads as the whole source. */
export function probeReach(p: KnowledgeSourceProbe, subject: string): string[] {
  if (p.users == null) return [`${subject} lists ${probeCount(p)}.`];
  const about = p.users_estimated ? "about " : "";
  const people = p.users === 1 ? `${about}1 person` : `${about}${p.users} people`;
  return [`${subject} reads the meetings of ${people}.`, `In the newest month of the first of them: ${probeCount(p)}.`];
}

/** The signed-in caller as one comparable string: a source view or dialog keyed by it
 *  resets, and a reply that lands under another caller is dropped. An ended session is
 *  the same caller, so open dialogs keep their input until the caller signs in again. */
export function actorScope(s: Pick<AppState, "identity" | "whoami">): string {
  return JSON.stringify([
    s.identity?.org,
    s.whoami?.org,
    s.whoami?.subject,
    s.whoami && wieldedRoles(s.whoami),
    s.whoami?.is_service_account,
  ]);
}

/** A row a source worker owns: the server pauses, resumes, refreshes and removes it and
 *  replaces a registration's selection, serves no other change of it and shows none of
 *  its details, and answers its kind as `mcp` whichever marker the row carries. */
export function isWorkerSource(s: Pick<KnowledgeSource, "kind">): boolean {
  return s.kind === "mcp";
}

/** The reader options a sentence of `readerOptionLines` words; it lists any other as sent. */
const WORDED_READER_OPTIONS = new Set(["markdown_alternate", "follow_redirects", "drop_leading_blockquote_prefix"]);

/** A reported option's value as `readerOptionLines` lists it: one level of values as its
 *  first value with the rest in parentheses, as the CLI prints it. */
function readerOptionValue(value: ReaderOptionLeaf | Record<string, ReaderOptionLeaf>): string {
  if (typeof value !== "object") return String(value);
  const [head = "", ...rest] = Object.values(value).map(String);
  return rest.length ? `${head} (${rest.join(", ")})` : head;
}

/** An assigned source's reader options as sentences: the sitemap's Markdown sources,
 *  redirects and leading note when its worker's profile sets them, then every other
 *  option the reader reported as `name: value`, as any reader may report its own. A
 *  worker whose reader reports them sends them with each sync, so a source no sync has
 *  reported them for says when they appear, and for which readers. */
export function readerOptionLines(options: ReaderOptions | null | undefined): string[] {
  if (!options) return ["Reader options: shown after the first sync, for a reader that reports them."];
  const lines: string[] = [];
  const alternate = options.markdown_alternate;
  if (alternate && typeof alternate === "object") {
    const suffix = `Markdown sources: by suffix (${String(alternate.suffix ?? "")})`;
    lines.push(
      alternate.mode === "llms_txt"
        ? `${suffix}, with the index ${String(alternate.index_path ?? "")} read.`
        : `${suffix}.`,
    );
  }
  if (options.follow_redirects === "same_origin") lines.push("Redirects: one hop on the same site.");
  if (options.drop_leading_blockquote_prefix === true) lines.push("Leading note removed.");
  const others = Object.entries(options).flatMap(([name, value]) =>
    WORDED_READER_OPTIONS.has(name) || value === null || value === false
      ? []
      : [`${name}: ${readerOptionValue(value)}`],
  );
  if (others.length) lines.push(`Other options: ${others.join(", ")}.`);
  return lines.length ? lines : ["Reader options: none set."];
}

/** A worker row an administrator assigned to a worker subject: the server names who syncs
 *  it and who manages it. The subject that assigned it edits, pauses, resumes and removes
 *  it. */
export function isAssignedSource(s: Pick<KnowledgeSource, "kind" | "worker_subject" | "managed_by">): boolean {
  return isWorkerSource(s) && !!s.worker_subject && !!s.managed_by;
}

/** The two kinds of worker source: a source worker's registration, which its owner reads,
 *  and a source assigned to a worker subject, which every reader of its place reads. */
export type WorkerKind = "registered" | "assigned";

/** A worker source's kind; null for any other source. */
export function workerKind(s: Pick<KnowledgeSource, "kind" | "worker_subject" | "managed_by">): WorkerKind | null {
  if (!isWorkerSource(s)) return null;
  return isAssignedSource(s) ? "assigned" : "registered";
}

/** The assignment the server answered the subject that assigned the source, which Edit
 *  assignment and a revision's Approve send back; null when the answer lacks a field the
 *  assignment needs, names a selection the edit dialog has no field for, or carries a
 *  generation a browser would send back rounded. */
export function heldAssignment(detail: KnowledgeSourceDetail): SourceAssignment | null {
  const a = detail.assignment;
  const items = Array.isArray(detail.items) ? detail.items.map((item) => item.id) : [];
  if (
    !a ||
    !detail.worker_subject ||
    !detail.reader ||
    !a.ref ||
    !a.profile_digest ||
    !Number.isSafeInteger(a.generation) ||
    (a.selection !== "selected" && a.selection !== "listed") ||
    typeof a.changed_since !== "boolean" ||
    typeof detail.paused !== "boolean" ||
    typeof detail.max_documents !== "number" ||
    !Number.isSafeInteger(detail.max_documents) ||
    items.length === 0 ||
    (a.selection === "listed" && items.length !== 1) ||
    !items.every((id): id is string => typeof id === "string" && id !== "")
  )
    return null;
  return {
    name: detail.name,
    worker_subject: detail.worker_subject,
    reader: detail.reader,
    ref: a.ref,
    generation: a.generation,
    profile_digest: a.profile_digest,
    selection: a.selection,
    changed_since: a.changed_since,
    items: items.map((id) => ({ id })),
    max_documents: detail.max_documents,
    paused: detail.paused,
  };
}

/** Who looks at a source: what a worker source's row offers them, and whether the
 *  exclusion buttons of a source's details carry a reason. */
export interface SourceCaller {
  /** The signed-in subject. */
  subject: string | undefined;
  /** The place's administrator. */
  admin: boolean;
  /** Holds the writer role on the place. */
  writer: boolean;
  /** An org admin of the place's org, who manages an assigned source as its registrant does. */
  orgAdmin: boolean;
  /** The place takes no new source: only a removal is served there. */
  closed: boolean;
}

/** One item of a worker source's row menu. `reason`: why it cannot be used now. */
export interface SourceAction {
  action:
    | "edit-assignment"
    | "edit-selection"
    | "pause"
    | "resume"
    | "sync"
    | "accept-absent"
    | "link"
    | "unlink"
    | "unlink-reader"
    | "retire";
  reason?: string;
}

/** Why a request starts no turn on a source whose access the provider withdrew. */
const WITHDRAWN = "Access was withdrawn at the provider. Assign the source again to sync it.";

/** Why Sync now cannot be used on a worker source: its access was withdrawn, or it is
 *  paused, the first winning; undefined when it can. */
function syncRefusal(s: Pick<KnowledgeSource, "paused" | "managed_by" | "sync">, kind: WorkerKind): string | undefined {
  if (kind === "assigned" && s.sync.status === "revoked") return WITHDRAWN;
  if (s.paused !== true) return undefined;
  return kind === "assigned" ? `Paused by ${s.managed_by}` : "Paused";
}

/** Why a caller cannot accept the loss of the copies a held retirement keeps: the server
 *  takes it only from the subject that assigned the source and from an org admin. */
export function acceptAbsentOnly(managedBy: string): string {
  return `Only ${managedBy}, who assigned this source, or an org admin can accept the loss.`;
}

/** The items a worker source's row offers this caller, in menu order; none for any other
 *  source, and for a caller with no standing on a source that holds no retirement and is
 *  no team source. It decides only what to offer: the server authorizes each call and its
 *  refusal is shown.
 *  - A source worker's registration, to its owner holding the writer role or to the
 *    place's administrator: Pause or Resume, Sync now unless it reads live, Retire. To
 *    that owner alone, Edit selection first, when the entry carries the registration's
 *    id: the server answers it only where it replaces selections, and answers an
 *    administrator's replacement `denied`.
 *  - A source assigned to a worker subject: to the subject that assigned it, Edit
 *    assignment first with the admin role (the server refuses everyone else, an org
 *    admin included), then Pause with the writer role and Resume with the admin role, as
 *    the server asks of each; Sync now to any writer; Retire to that subject or an org
 *    admin. While it holds a retirement (`sync.absent_held` above 0), Accept the loss
 *    after Sync now, to every caller, a reader included: usable by that subject and an
 *    org admin, unless the source is paused or its access withdrawn, and listed with
 *    who can accept for anyone else. A server that sends no count offers none. Where the
 *    server withheld the counts (`syncCountsWithheld`), that subject and an org admin are
 *    offered Accept the loss whatever the count reads: a retirement may be held.
 *  - Pause, Resume and a registration's Sync now need the entry's `paused`: a server that
 *    sends none does not serve them. A registration's also need its `worker` block: a
 *    worker row the server reads as neither kind carries none, and is only removed.
 *  - A team source, which is a registration that reads live and whose `access_rule`
 *    states `current_team_access`, before Retire: Link and Unlink to every caller the
 *    entry does not name as its owner, and Unlink a reader to the place's administrator,
 *    the owner included. No answer says whether the caller holds a link, so both are
 *    listed. A paused registration states another rule, so its row lists none of them.
 *  - A closed place: Retire, after a team source's two unlinks. */
export function sourceActions(
  s: Pick<
    KnowledgeSource,
    "kind" | "worker_subject" | "managed_by" | "owned_by_caller" | "paused" | "worker" | "sync" | "access_rule"
  > &
    Partial<Pick<KnowledgeSource, "access" | "credential_mode" | "counts_withheld">>,
  caller: SourceCaller,
): SourceAction[] {
  const kind = workerKind(s);
  if (!kind) return [];
  const registrant = kind === "assigned" && !!caller.subject && s.managed_by === caller.subject;
  const retires =
    kind === "assigned" ? registrant || caller.orgAdmin : caller.admin || (s.owned_by_caller === true && caller.writer);
  const team =
    kind === "registered" && s.worker?.mode === "live" && s.access_rule?.reader_policy === "current_team_access";
  const member = team && s.owned_by_caller !== true;
  const unlinks: SourceAction[] = [
    ...(member ? [{ action: "unlink" } as const] : []),
    ...(team && caller.admin ? [{ action: "unlink-reader" } as const] : []),
  ];
  // What a closed place still serves, and every menu's end.
  const last: SourceAction[] = [...unlinks, ...(retires ? [{ action: "retire" } as const] : [])];
  if (caller.closed) return last;
  const pauses =
    typeof s.paused === "boolean" &&
    (kind === "assigned" ? registrant && (s.paused ? caller.admin : caller.writer) : retires && !!s.worker);
  const syncs = kind === "assigned" ? caller.writer : pauses && s.worker?.mode !== "live";
  const edits = kind === "registered" && s.owned_by_caller === true && caller.writer && !!s.worker?.source_id;
  const reason = syncRefusal(s, kind);
  // A withheld count may hide a held retirement: those who may accept it are offered to.
  const held =
    kind === "assigned" &&
    ((s.sync.absent_held ?? 0) > 0 || (syncCountsWithheld(s) && (registrant || caller.orgAdmin)));
  // The acceptance asks no role of the browser: the server admits who may retire the source.
  const acceptReason = registrant || caller.orgAdmin ? reason : acceptAbsentOnly(s.managed_by ?? "");
  return [
    ...(registrant && caller.admin ? [{ action: "edit-assignment" } as const] : []),
    ...(edits ? [{ action: "edit-selection" } as const] : []),
    ...(pauses ? [{ action: s.paused ? "resume" : "pause" } as const] : []),
    ...(syncs ? [{ action: "sync", ...(reason ? { reason } : {}) } as const] : []),
    ...(held ? [{ action: "accept-absent", ...(acceptReason ? { reason: acceptReason } : {}) } as const] : []),
    ...(member ? [{ action: "link" } as const] : []),
    ...last,
  ];
}

/** The row menu's item that accepts the loss of the copies a held retirement keeps. */
export const ACCEPT_ABSENT_LABEL = "Accept the loss…";
/** The button that sends the acceptance. */
export const ACCEPT_ABSENT_SUBMIT = "Accept and sync";
/** What follows a refusal that recorded nothing. */
export const NOTHING_CHANGED = "Nothing was changed.";
/** What the dialog says when the server that answered did not read `accept_absent`: it
 *  recorded a plain full request, which retires no held copy. */
export const ACCEPT_ABSENT_IGNORED =
  "This server is a release behind: it requested a full sync and did not accept the loss. Try again after the upgrade.";

/** The title of the dialog that accepts the loss: how many copies go. */
export function acceptAbsentTitle(sync: Pick<KnowledgeSourceSync, "absent_held">, countsWithheld = false): string {
  if (countsWithheld) return "Accept the loss of the documents the source no longer lists?";
  return `Accept the loss of ${documentsWord(sync.absent_held ?? 0)}?`;
}

/** What accepting does, under the title: how many copies the source's last full listing
 *  no longer names, of how many when the server says, and what the full sync does to them. */
export function acceptAbsentDescription(
  name: string,
  sync: Pick<KnowledgeSourceSync, "absent_held" | "copies">,
  countsWithheld = false,
): string {
  if (countsWithheld)
    return `Your labels may hide a document of this namespace, or could not be read, so how many copies the last full listing of ${name} no longer names is not shown. Accepting lets the next full sync retire every copy its listing no longer names, past the share guard, whether or not a retirement is held now. Retired copies leave search. If the source lists a document again, a later sync imports it again.`;
  const held = sync.absent_held ?? 0;
  const copies = sync.copies ?? 0;
  const lost = copies > 0 ? `${held} of its ${copies} documents` : documentsWord(held);
  return `The last full listing of ${name} no longer names ${lost}. Accepting requests a full sync that retires every copy the source no longer lists. Retired copies leave search. If the source lists a document again, a later sync imports it again.`;
}

/** The toast after the server took the acceptance. The answer's `copies` word reads
 *  `kept`, which holds only until the turn runs, so it is not worded here. */
export function acceptAbsentRequested(name: string): string {
  return `Full sync requested for ${name}. Copies the source no longer lists are retired when it runs.`;
}

/** The label before the time a source's last full listing completed, in its details. */
export const LAST_FULL_LISTING = "Last full listing";

/** The label of the time a change notification last asked for a sync, in a source's details. */
export const LAST_HINT = "Last hint";

/** What follows that time: the share of written documents the notifications' syncs wrote,
 *  or "" while the server answers none. */
export function hintShareText(share: number | null | undefined): string {
  return share == null ? "" : ` · ${Math.round(share * 100)}% first seen by a hint`;
}

// A map, so a word that happens to name an object member has no sentence.
const COPIES_WORDS = new Map([
  ["kept", "Stored copies are kept."],
  ["retiring", "Its stored copies will be removed."],
  // A removed rolling source's: its terms keep no copy once it is removed.
  ["purging", "Its copies are being deleted for good."],
  ["none", "No copy you can read is stored for this source."],
]);

/** What a call did to a worker source's stored copies, from the server's word alone:
 *  "" for an answer without one, so nothing is claimed that the server did not say, and a
 *  word this dashboard does not know as it was sent. `action`: the call was a pause,
 *  after which kept copies are not served. */
export function copiesWords(out: SourceCopies, action?: SourceAction["action"]): string {
  const word = out.copies ?? "";
  if (word === "expiring") {
    const at = (time: string | undefined) => listTimeTitle(time) || (time ?? "");
    return `Its copies are withheld after ${at(out.copies_withheld_at)} and deleted on ${at(out.copies_delete_at)} unless it is resumed and verified.`;
  }
  const words = COPIES_WORDS.get(word) ?? word;
  return word === "kept" && action === "pause" ? `${words} They are not served while it is paused.` : words;
}

/** What the server behind a worker account supports, as its panel shows it: the keys of
 *  the answer in the panel's order, each with its label and one sentence. A key that is
 *  not listed here has no row. */
export const CAPABILITY_ROWS = [
  {
    key: "listing",
    label: "Lists its resources",
    sentence: "Loom can show what this account can read, so you can pick from a list.",
  },
  { key: "search", label: "Search", sentence: "Loom can search this server for resources by words." },
  {
    key: "revisions",
    label: "Revisions",
    sentence: "A read names a revision. Without one, Loom tells a change by comparing content.",
  },
  {
    key: "subscriptions",
    label: "Change notices for a resource",
    sentence: "The server can tell Loom that a resource changed, so a refresh comes sooner.",
  },
  {
    key: "list_changes",
    label: "Change notices for the list",
    sentence: "The server can tell Loom that its list of resources changed.",
  },
  {
    key: "complete_enumeration",
    label: "A complete list",
    sentence: "Nothing in a list promises to be everything this account can read.",
  },
  {
    key: "removal_evidence",
    label: "Proof that a resource was removed",
    sentence:
      "The server gives no proof that a resource is gone. A stored copy is removed only when the server denies the read.",
  },
  {
    key: "document_permissions",
    label: "Per-document permissions",
    sentence: "Loom cannot read who may see a document on this server, so copies stay with their owner.",
  },
] as const;

export type CapabilityKey = (typeof CAPABILITY_ROWS)[number]["key"];

export interface CapabilityWord {
  text: string;
  tone: Extract<SyncTone, "ok" | "muted">;
}

// A map, so a word that happens to name an object member reads as not known.
const CAPABILITY_WORDS = new Map<unknown, CapabilityWord>([
  ["supported", { text: "Yes", tone: "ok" }],
  ["unsupported", { text: "No", tone: "muted" }],
]);

const NOT_KNOWN: CapabilityWord = { text: "Not known", tone: "muted" };

/** One capability's word and its tone. Whatever this dashboard cannot place (`unknown`, a
 *  later server's word, an absent key) reads "Not known", so nothing but `supported` is
 *  ever shown as support. */
export function capabilityWord(value: unknown): CapabilityWord {
  return CAPABILITY_WORDS.get(value) ?? NOT_KNOWN;
}

/** What a pause, a resume or a refresh of a worker source says when the server that
 *  answered refuses it with `SOURCE_WORKER_OWNED`: a replica that does not serve them yet. */
export const WORKER_CONTROL_UNSERVED =
  "Not changed: the server that answered does not pause or refresh worker sources yet. Try again.";

/** Whether the server withheld a source's private details from this caller: every source
 *  but a shared one holds at least one item, so one answered with none had them withheld. */
export function detailsHidden(s: Pick<KnowledgeSource, "credential_mode" | "items">): boolean {
  return s.credential_mode !== "shared" && !s.items?.length;
}

/** One document a source's exclusion list keeps out of it, as knowledge.source.inspect
 *  lists it. */
export interface KnowledgeSourceExclusion {
  /** The address of the copy that was excluded: what lets the document back in. */
  source_uri: string;
  /** The upstream's id of the document; the address for a source Loom reads itself. */
  document_id: string;
  /** The copy's title when it was excluded; "" when it had none. */
  title: string;
}

/** knowledge.source.exclude: the list's size after the call and the copies it retired. */
export interface KnowledgeSourceExcludeResult {
  name: string;
  /** How many documents the list holds now. */
  excluded: number;
  /** The addresses of the copies this call retired. */
  retired: string[];
  /** The request fields the server did not read: one a release behind names `reason` and
   *  `requester`. */
  ignored_args?: string[];
}

/** Whether a source keeps an exclusion list: one whose copies live in the namespace
 *  itself, assigned to a worker subject or added with a shared credential. A mirrored
 *  source and a source worker's registration have none. */
export function hasExclusionList(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "managed_by" | "credential_mode" | "access">,
): boolean {
  if (isAssignedSource(s)) return true;
  return s.credential_mode === "shared" && s.access === "namespace" && !isWorkerSource(s);
}

/** Why this caller cannot change a source's exclusion list; null when they can. The
 *  server takes a change of an assigned source's list only from the subject that assigned
 *  it and from an org admin, and of any other list from an administrator of the
 *  place. It decides only what to offer: the server authorizes the call. */
export function exclusionRefusal(
  s: Pick<KnowledgeSource, "kind" | "worker_subject" | "managed_by">,
  caller: SourceCaller,
  noun: PlaceNoun,
): string | null {
  if (isAssignedSource(s)) {
    if ((!!caller.subject && s.managed_by === caller.subject) || caller.orgAdmin) return null;
    return `Only ${s.managed_by}, who assigned this source, or an org admin can change what it excludes.`;
  }
  return caller.admin ? null : `Only an administrator of this ${noun} can change what its sources exclude.`;
}

/** What a source's row says of its exclusion list: "3 excluded"; "" for none and for a
 *  server that sends no count. */
export function excludedWords(n: number | null | undefined): string {
  return n && n > 0 ? `${n} excluded` : "";
}

const SOURCE_TAG = "source:";
/** The tag every copy a source stores carries beside the tag that names the source. */
const SOURCE_COPY_TAG = "source-kind:design_doc";

/** The source a document is a copy of, from its tags: the name after `source:` in the
 *  first tag that starts with it, only when the tags also say the document is a source's
 *  copy; "" for any other document. */
export function sourceOfTags(tags: readonly string[] | null | undefined): string {
  if (!tags?.includes(SOURCE_COPY_TAG)) return "";
  return tags.find((t) => t.startsWith(SOURCE_TAG))?.slice(SOURCE_TAG.length) ?? "";
}

/** The button on a listed document that excludes it, and the confirm's button. */
export const EXCLUDE = "Exclude";
/** The button on an excluded document that lets it back in, and the confirm's button. */
export const LET_BACK_IN = "Let back in";

/** The confirm before a document is excluded from its source. */
export function excludeConfirm(source: string, title: string) {
  return {
    title: `Exclude this document from ${source}?`,
    message: `${title} leaves search now and later syncs skip it. The source itself is not changed. You can let it back in from the source's details.`,
    confirmLabel: EXCLUDE,
    danger: true,
  };
}

/** The confirm before an excluded document is let back in. */
export function letInConfirm(source: string, title: string) {
  return {
    title: `Let ${title} back in?`,
    message: `Loom requests a full sync of ${source}. The document is imported again when it runs, if the source still lists it.`,
    confirmLabel: LET_BACK_IN,
  };
}

/** The server's word for an exclusion list it cannot decode. */
const EXCLUSIONS_UNREADABLE = "exclusions_unreadable";

/** Whether Loom cannot read a source's exclusion list: an assigned source says so by its
 *  blocked turn's reason, and a source Loom reads itself by its last turn's error. */
export function exclusionsUnreadable(sync: Pick<KnowledgeSourceSync, "reason" | "error">): boolean {
  return sync.reason === EXCLUSIONS_UNREADABLE || sync.error === EXCLUSIONS_UNREADABLE;
}

/** The heading of a source's exclusion list in its details. */
export const EXCLUDED_HEADING = "Excluded";
/** The exclusion list of a source that excludes nothing. */
export const NONE_EXCLUDED = "No document is excluded.";
/** In place of the empty line while the server cannot read the list. */
export const EXCLUSIONS_UNREADABLE_LINE =
  "Loom cannot read this source's exclusion list, so the source is not synced. Excluding one of its documents writes the list again.";
/** The Library row menu's item that excludes a source's document. */
export const EXCLUDE_FROM_SOURCE = "Exclude from its source…";
/** Where an assigned source's documents are listed, in its details. */
export const DOCUMENTS_IN_LIBRARY = "This source's documents are listed in Documents.";
/** The button under it that filters the Library to the source. */
export const SHOW_ITS_DOCUMENTS = "Show its documents";
/** What follows a refused exclusion that wrote nothing. */
export const NOTHING_EXCLUDED = "Nothing was excluded.";
/** Why no change of the list starts after the session ended. */
export const SIGN_IN_TO_EXCLUDE = "Sign in again to use this.";

/** The rows of an assigned source's details, in their order: who syncs it, the reader
 *  that worker runs, what it reads, how many documents it keeps at most, who assigned
 *  it, and the start of the address of each of its copies. */
export const ASSIGNED_ROWS = {
  worker: "Assigned to",
  reader: "Reader",
  reads: "Reads",
  limit: "Document limit",
  manager: "Assigned by",
  prefix: "Address prefix",
  derived: "Derived",
  ownerWebhook: "Erasure notice",
  mailboxes: "Mailboxes",
  terms: "Terms",
} as const;
/** What the Derived row says of a source whose card says its documents are derived. */
export const DERIVED_LINE = "Rows are produced from Loom reads; each declares what it came from.";
/** What the Erasure notice row says, to a namespace admin, of a source with an owner webhook. */
export const OWNER_WEBHOOK_LINE = "Notifies its owner on erasure.";
/** The document limit of an assigned source that has none. */
export const NO_DOCUMENT_LIMIT = "None";

/** The accessible name of a listed document's Exclude button. */
export function excludeLabel(title: string): string {
  return `${EXCLUDE} ${title}`;
}

/** The accessible name of an excluded document's button; the visible words start it. */
export function letInLabel(title: string): string {
  return `${LET_BACK_IN}: ${title}`;
}

/** The toast after the server excluded a document; `unrecorded`: by a server a release
 *  behind, which records neither why nor who asked. */
export function excludedToast(title: string, unrecorded = false): string {
  const said = `Excluded ${title}. It left search.`;
  return unrecorded
    ? `${said} The server that answered is a release behind and did not record the reason or requester.`
    : said;
}

/** The toast after the server let a document back in. */
export function letInToast(source: string, title: string): string {
  return `${title} is let back in. A full sync of ${source} was requested.`;
}

/** The badge of an excluded document that Let back in restores. */
export const RESTORABLE_CHIP = "Restorable";
/** The badge of a document an exclusion rule deleted for good. */
export const DELETED_FOR_GOOD_CHIP = "Deleted for good";
/** An exclusion rule's badge in Excluded: "2 deleted for good", "nothing deleted yet". */
export function deletedForGoodCount(n: number | null): string {
  if (n === null) return "count withheld";
  return n > 0 ? `${n} deleted for good` : "nothing deleted yet";
}
/** The button on an exclusion rule's row in Excluded: it opens the rule where it is removed. */
export const OPEN_THE_RULE = "Open the rule";
/** What a reader who is not an admin is told of a source's rules: "3 exclusion rules". */
export function ruleCountLine(n: number): string {
  return n === 1 ? "1 exclusion rule" : `${n} exclusion rules`;
}
/** A rule the server could not read, in its row. */
export const UNREADABLE_RULE = "A rule Loom couldn't read";

/** An exclusion rule in words, as the SDK's `loom sources rules list` says it
 *  (`cli_source_rules.rule_label`): "Title contains '[privileged]'", "Attended by
 *  ana@acme.com", "Meeting 84512345678 on Dec 20, 2026 (Europe/Berlin)"; a document rule's
 *  note, else its address. */
export function ruleLabel(rule: { kind: string; value: Record<string, string>; note?: string }): string {
  const v = rule.value ?? {};
  switch (rule.kind) {
    case "title_contains":
      return `Title contains '${v.text ?? ""}'`;
    case "participant":
      return `Attended by ${v.email ?? v.slack_user_id ?? v.speaker_name ?? ""}`;
    case "meeting":
      return `Meeting ${v.meeting_id ?? ""}`;
    case "occurrence":
      return `Meeting ${v.meeting_id ?? ""} on ${utcDate(v.date) || v.date || ""} (${v.timezone ?? ""})`;
    case "thread":
      return v.permalink ? `Thread ${v.permalink}` : `Thread ${v.channel_id ?? ""} ${v.thread_ts ?? ""}`;
    case "document":
      return rule.note || v.address || "One document";
    case "author":
      return v.non_human ? "Written by a bot or integration" : `Written by ${v.author_id ?? ""}`;
    case "label":
      return `Labelled '${v.label ?? ""}'`;
    case "container":
      return `In ${v.container_id ?? ""}`;
    case "path_prefix":
      return `Under ${v.path ?? ""}`;
    case "min_length":
      return `Shorter than ${v.chars ?? ""} characters`;
  }
  return UNREADABLE_RULE;
}

/** The days a recording source lists back when its config names none. */
export const BACKFILL_DAYS = 30;

/** The days a source lists back: its config's `backfill_days`, else `BACKFILL_DAYS`. */
export function backfillDaysOf(config: Record<string, unknown> | null | undefined): number {
  const days = config?.backfill_days;
  return typeof days === "number" && Number.isInteger(days) ? days : BACKFILL_DAYS;
}

const STORE_STILL: Record<string, { it: string; that: string }> = {
  gdrive: { it: "Drive still has it", that: "that Drive still has" },
  notion: { it: "Notion still has it", that: "that Notion still has" },
  linear: { it: "Linear still has it", that: "that Linear still has" },
  slack: { it: "Slack still has it", that: "that Slack still has" },
};

/** The store in a let-back-in or rule-removal sentence, as the SDK's CLI words it
 *  (`cli_source_rules.STORE_STILL`): "if Zoom still lists it (last 30 days)", with the days
 *  a recording source lists back, "2 that Drive still has". */
export function storeStill(kind: string, backfillDays = BACKFILL_DAYS): { it: string; that: string } {
  if (kind === "recording")
    return {
      it: `Zoom still lists it (last ${backfillDays} days)`,
      that: `that Zoom still lists (last ${backfillDays} days)`,
    };
  return STORE_STILL[kind] ?? { it: "the store still has it", that: "that the store still has" };
}

/** The confirm before a document rule is removed: the document it deleted for good is read
 *  again if the store still has it. */
export function letBackInRuleConfirm(title: string, source: string, kind: string, backfillDays = BACKFILL_DAYS) {
  return {
    title: `Let '${title}' back in?`,
    message: `It was deleted for good. ${source} reads it again at its next sync if ${storeStill(kind, backfillDays).it}, and mines its decisions again if mining is on.`,
    confirmLabel: LET_BACK_IN,
  };
}

/** Exclude from its source…'s choices on a source that takes exclusion rules, and the
 *  group that holds them. */
export const EXCLUDE_CHOICES_LABEL = "How to exclude it";
export const RESTORABLE_CHOICE = "Keep a restorable copy for 89 days";
export const DELETE_FOR_GOOD = "Delete for good now";
/** The button that confirms Delete for good now. */
export const DELETE_FOR_GOOD_BUTTON = "Delete for good";
/** The choice of a Zoom transcript's meeting rule. */
export function neverReadSeries(meetingId: string): string {
  return `Never read this meeting series (meeting ${meetingId})`;
}
/** Why a copy a legal hold covers offers no restorable exclusion: excluding retires the
 *  copy, which the hold refuses, while a document rule's deletion waits for the hold. */
export const HELD_NOT_RESTORABLE =
  "It's on legal hold, so it can't be excluded now. Deleting for good waits until no hold covers it.";

/** A rule an add asked for that a stored rule already says, as its dry run names it. */
export function ruleAlreadySays(ruleId: string): string {
  return `Rule ${ruleId} already says this.`;
}

/** Delete for good now on a copy a stored document rule already deletes: the copy is still
 *  listed, so a legal hold keeps it. */
export function heldByRuleBody(ruleId: string): string {
  return `${ruleAlreadySays(ruleId)} It's on legal hold: Loom deletes it for good once no hold covers it.`;
}

/** The title of Exclude from its source… on a source that takes exclusion rules, and the
 *  line under it. */
export function excludeTitle(title: string, source: string): string {
  return `Exclude '${title}' from ${source}?`;
}
export function excludeDescription(source: string): string {
  return `${source} won't write it again.`;
}

/** While the series choice's dry run counts. */
export function countingSeries(meetingId: string): string {
  return `Counting the stored transcripts of meeting ${meetingId}`;
}

/** The toast after a document rule deleted its document. */
export function deletedForGoodToast(title: string, source: string): string {
  return `Excluded ${title} and deleted it for good. ${source} won't read it again.`;
}

/** The toast after a document rule was added whose counts the server withheld: whether a
 *  legal hold keeps the document is not answered. */
export function withheldDeletedToast(title: string, source: string): string {
  return `Excluded ${title}. Loom deletes it for good once no legal hold covers it. ${source} won't read it again.`;
}

/** The toast after a document rule was added on a document a legal hold keeps. */
export function heldDeletedToast(title: string): string {
  return `Excluded ${title}. It stays under its legal hold and is deleted for good when the hold is released.`;
}

/** The toast after a meeting rule was added from a transcript: when its stored
 *  transcripts are deleted, which the row's Cancel stops; `change` absent when it matched
 *  none. */
export function seriesRuleToast(source: string, meetingId: string, change: PendingChange | undefined): string {
  const never = `${source} never reads meeting ${meetingId} again.`;
  if (!change) return never;
  if (foundNothing(change))
    return `${never} The rule takes effect ${momentAhead(change.deletes_at)}. Until then, Cancel on the source's row stops it.`;
  const what = change.documents === null ? "stored transcripts" : typedCounts(change.by_type, change.documents);
  return `${never} Its ${what} will be deleted ${momentAhead(change.deletes_at)}. Until then, Cancel on the source's row stops it.`;
}

/** "2 decisions a person kept stay, marked 'Source gone'." */
function keptDecisions(n: number, exact: boolean): string {
  return `${exact ? "" : "At least "}${plural(n, "decision")} a person kept ${n === 1 ? "stays" : "stay"}, marked 'Source gone'.`;
}

/** The restorable choice: the copy leaves search and comes back with Let back in, and the
 *  decisions mined from it, once `knowledge.inspect` counted them (null: not yet, or the
 *  read failed). */
export function restorableChoiceBody(effects: { unfrozen: number; frozen: number } | null): string {
  const lines = ["It leaves search now, and you can let it back in from the source's details (Excluded)."];
  if (effects && effects.unfrozen > 0)
    lines.push(
      `${plural(effects.unfrozen, "decision")} mined from it will be retired. Restoring it within 14 days also brings ${effects.unfrozen === 1 ? "it" : "them"} back; after that, only the document comes back.`,
    );
  if (effects && effects.frozen > 0) lines.push(keptDecisions(effects.frozen, true));
  return lines.join(" ");
}

/** Delete for good now: what the document rule deletes at once, by its dry run. A meeting
 *  transcript is read again only with its meeting. */
export function deleteForGoodBody(would: WouldDelete, transcript: boolean): string {
  const what = transcript ? "transcript" : "document";
  const again = transcript ? "this meeting" : "it";
  // Withheld counts say nothing of a hold or of the decisions mined from the copy.
  if (would.counts_withheld)
    return `Loom deletes this ${what} for good, now or once no legal hold covers it, and never reads ${again} again. This cannot be undone.`;
  const atLeast = would.decisions_exact ? "" : "at least ";
  const deleted = would.decisions_deleted ?? 0;
  const mined = deleted > 0 ? ` and ${atLeast}${plural(deleted, "decision")} mined only from it` : "";
  const lines = [`Loom deletes this ${what}${mined} now, and never reads ${again} again. This cannot be undone.`];
  const kept = would.decisions_kept ?? 0;
  if (kept > 0) lines.push(keptDecisions(kept, would.decisions_exact ?? false));
  return lines.join(" ");
}

/** Delete for good now on a copy a legal hold covers: the rule applies now, the deletion
 *  when no hold covers the copy. `decisions`: those mined only from it, once counted. */
export function heldDeleteBody(source: string, transcript: boolean, decisions: number | null): string {
  const mined = decisions ? ` and ${plural(decisions, "decision")} mined only from it` : "";
  return `This ${transcript ? "transcript" : "document"} is under a legal hold. Loom keeps it until no hold covers it, then deletes it${mined}. ${source} never reads ${transcript ? "this meeting" : "it"} again from now.`;
}

/** "This transcript", "Its 12 stored transcripts, this one included,", "2 other stored
 *  transcripts": a count of a series' stored transcripts, with or without the one Exclude
 *  from its source… opened on. */
function seriesTranscripts(n: number, withThis: boolean): string {
  if (!withThis) return `${n} other stored ${n === 1 ? "transcript" : "transcripts"}`;
  return n === 1 ? "This transcript" : `Its ${n} stored transcripts, this one included,`;
}

/** Never read this meeting series: what the meeting rule's dry run counts. `thisHeld`: a
 *  legal hold covers the transcript the dialog opened on, so it waits with the held ones. */
export function seriesBody(meetingId: string, would: WouldDelete | null, thisHeld: boolean): string[] {
  const lines = [`Loom stops reading meeting ${meetingId} now: none of its meetings is downloaded again.`];
  if (!would) return lines;
  if (would.counts_withheld || would.documents === null) {
    lines.push(
      `${PREVIEW_COUNTS_WITHHELD} Its stored transcripts, including those you cannot read, will be deleted for good 1 hour after you confirm.`,
    );
    return lines;
  }
  if (would.documents > 0) {
    const atLeast = would.decisions_exact ? "" : "at least ";
    const deleted = would.decisions_deleted ?? 0;
    const mined =
      deleted > 0
        ? ` and ${atLeast}${plural(deleted, "decision")} mined only from ${would.documents === 1 ? "it" : "them"}`
        : "";
    lines.push(
      `${seriesTranscripts(would.documents, !thisHeld)}${mined} will be deleted for good 1 hour after you confirm.`,
    );
  }
  const kept = would.decisions_kept ?? 0;
  if (kept > 0) lines.push(keptDecisions(kept, would.decisions_exact ?? false));
  const held = would.documents_on_hold ?? 0;
  if (held > 0)
    lines.push(
      `${seriesTranscripts(held, thisHeld)} ${held === 1 ? "is" : "are"} on legal hold and will be deleted when the hold is released.`,
    );
  return lines;
}

/** What a refused change of an exclusion list says, by what the server refused. */
export const EXCLUSION_REFUSALS = {
  behind: {
    exclude: "This server is a release behind and cannot exclude documents yet. Try again after the upgrade.",
    "let-in": "This server is a release behind and cannot let documents back in yet. Try again after the upgrade.",
  },
  notACopy: (source: string) => `This document is no longer a copy of ${source}.`,
  listFull: "The exclusion list is full. Let a document back in first.",
  registrant: (source: string) =>
    `Only the subject that assigned ${source}, or an org admin, can change what it excludes.`,
} as const;

/** What Add a source holds for a source assigned to a worker subject, as typed: numbers
 *  stay text until they are sent, and the documents and the container are held apart so
 *  a change of selection loses neither. The name is the form's own. */
export interface AssignmentDraft {
  workerSubject: string;
  reader: string;
  ref: string;
  generation: string;
  profileDigest: string;
  selection: "selected" | "listed";
  documents: string;
  container: string;
  changedSince: boolean;
  maxDocuments: string;
  paused: boolean;
  /** Who reads the copies: every reader of the namespace, or each copy's own list. */
  access: "namespace" | "mirrored";
  /** Of a source every reader of the namespace reads: whether its provider restricts items
   *  per person; "" until chosen. */
  upstreamRights: "" | "per_item" | "none";
  /** How long a mirrored copy's list is trusted, in `trustUnit`; "" for the default. */
  trust: string;
  trustUnit: "hours" | "minutes";
  /** Of a table or push source: the webhook told of an erasure of its documents, "" for
   *  none, and whether its documents are produced from Loom reads. */
  ownerWebhook: string;
  derived: boolean;
}

/** The reader of a source whose documents the owner's own service sends (`PushSession`
 *  in the SDKs), and the profile digest every push source is assigned with: SHA-256 of
 *  `loom push contract 1`, as the server and the SDKs hold it. */
export const PUSH_READER = "push";
export const PUSH_PROFILE_DIGEST = "496002fa3640d826b415861a8df681f4efbd74b85c29cbcf9c63dcceae4e8ed6";

/** What the push choice fills in: a push source is assigned with its reader, its digest
 *  and the one listed item `*`, its whole set. */
export const PUSH_ASSIGNMENT = {
  reader: PUSH_READER,
  profileDigest: PUSH_PROFILE_DIGEST,
  selection: "listed",
  container: "*",
} as const satisfies Partial<AssignmentDraft>;

/** The readers whose sources name an owner webhook and may say they are derived. */
export const OWNER_READERS: readonly string[] = ["table", PUSH_READER];

/** The readers that read an upstream through an approved mapped spec. */
const MAPPED_READERS: readonly string[] = ["mcp_mapped", "http_mapped"];

/** Whether a worker source running `reader` declares its upstream's rights: any but one
 *  running a mapped spec, which takes no declaration and, read by everyone in the
 *  namespace, always needs the acknowledgement. */
export function declaresRights(reader: string): boolean {
  return !MAPPED_READERS.includes(reader.trim());
}

/** Seconds in words, as a whole number of hours, else of minutes. */
export function durationWords(seconds: number): string {
  const unit = (n: number, word: string) => `${n.toLocaleString("en-US")} ${word}${n === 1 ? "" : "s"}`;
  return seconds % 3600 === 0 ? unit(seconds / 3600, "hour") : unit(Math.round(seconds / 60), "minute");
}

/** An untyped assignment: documents named one by one, the server's default document
 *  limit, not paused, read by every reader of the namespace. */
export function emptyAssignmentDraft(): AssignmentDraft {
  return {
    workerSubject: "",
    reader: "",
    ref: "",
    generation: "",
    profileDigest: "",
    selection: "selected",
    documents: "",
    container: "",
    changedSince: false,
    maxDocuments: "2000",
    paused: false,
    access: "namespace",
    upstreamRights: "",
    trust: "",
    trustUnit: "hours",
    ownerWebhook: "",
    derived: false,
  };
}

/** The tail of a refusal that stored nothing. */
export const NOTHING_SAVED = "Nothing was saved.";

/** Add a source's third account: a source a worker subject reads through its host's
 *  connection. Its form, its review and what each answer says. */
export const ASSIGN_WORDS = {
  choice: "A worker subject's connection",
  hint: "A worker subject reads the documents through a connection its host holds and uploads copies. Loom holds no credential.",
  about:
    "Name the worker subject, its reader and what it reads. A review says who will read the copies before anything is saved.",
  beforeReviewing: "Before reviewing",
  withdrawn: (title: string) =>
    `Only an admin of ${title} assigns a source to a worker subject there: the account is now My connected account.`,
  workerSubject: "Worker subject",
  workerSubjectNote: "The subject of the agent that reads the source. It cannot be your own.",
  sender: "Who sends the documents",
  senderWorker: "A worker the host runs",
  senderPush: "Push (owner's service)",
  senderPushHint:
    "Your own service sends the documents with PushSession. The reader, the profile digest and the one item * are filled in; the connection reference is a label of your own.",
  reader: "Reader",
  readerNote:
    "The reader the host uses for this connection, as the host names it: table for a table the worker reads, push for documents your own service sends. Its options are set in the worker's profile; a reader that reports them shows them on the source after its first sync.",
  ownerWebhook: "Owner webhook",
  ownerWebhookNone: "None",
  ownerWebhookNote:
    "Told when an erasure removes documents of this source, so the owner erases its own copy. Only this namespace's webhooks that take source.erasure_notice are listed.",
  ownerWebhooksUnread: "This namespace's webhooks could not be read; the source names none.",
  derived: "Rows are produced from Loom reads",
  derivedNote: "Each document then declares the namespaces it was produced from; one that declares nothing is refused.",
  host: "From the host",
  hostNote: "Copy these three values from the host that runs the worker. Loom refuses a turn whose values differ.",
  ref: "Connection reference",
  generation: "Generation",
  generationWrong: "The generation is a whole number from 1.",
  digest: "Profile digest",
  digestNote: "Enter 64 hexadecimal characters.",
  selection: "Selection",
  selected: "Documents named one by one",
  listed: "One container, listed on every pass",
  items: "Items",
  containerNote: "The id of the one container. Every reader of the namespace sees it.",
  changedSince: "Changed since",
  changedSinceNote: "Each pass asks the container only for what changed since the last pass.",
  paused: "Start paused",
  pausedNote: "Nothing is imported until the source is resumed from its row.",
  whoReads: "Who reads",
  everyone: "Everyone in this namespace",
  listedPeople: "Only the people each document's list names",
  needsFleet: "Needs every replica on this release",
  mirroredOff: "Needs mirrored sources, which are off or not ready yet on this deployment",
  upstreamRights: "The provider's item permissions",
  perItemRights: "Some items are only for some people",
  noRights: "Every item is meant for the whole namespace",
  upstreamRightsNote:
    "Every reader of this namespace reads every copy. Say whether the provider lets only some people open some items.",
  ackChanged: `What the source exposes, or who reads it, changed since the review. Review again. ${NOTHING_SAVED}`,
  trust: "Trust each list for",
  trustUnit: "Unit",
  hours: "Hours",
  minutes: "Minutes",
  trustWrong: "Enter a whole number from 1, or leave it empty.",
  limitsLater: "Limits show when you review",
  limits: (floor: number, ceiling: number, fallback: number) =>
    `Between ${durationWords(floor)} and ${durationWords(ceiling)}, the cap a platform admin sets for this deployment; ${durationWords(fallback)} when left empty`,
  ofThePeople: (title: string) => `Of the people who can see ${title}:`,
  named: (count: number, listed: boolean) =>
    listed
      ? "1 container named."
      : count === 1
        ? "1 document named."
        : `${count.toLocaleString("en-US")} documents named.`,
  alreadyAssigned: (name: string) =>
    `A source named ${name} is already assigned here. Choose another name, or edit its assignment from its row.`,
  ruleUnstated:
    "This server did not say who can read the copies, so the source cannot be assigned yet. Review again in a moment.",
  audienceChanged: (title: string) => `Who can see ${title} changed since the review. ${NOTHING_SAVED} Review again.`,
  audienceUnread: (title: string) => `Who can see ${title} could not be read again. ${NOTHING_SAVED} Review again.`,
  assigned: (name: string, worker: string, paused: boolean) =>
    paused
      ? `Assigned ${name} to ${worker}. It is paused: resume it from its row to start importing.`
      : `Assigned ${name} to ${worker}. It imports at the worker's next turn.`,
  assignedMeanwhile: (name: string) => `${name} was assigned while you reviewed. This save changed that assignment.`,
  selfAssigned: `Assign the source to a subject other than your own. ${NOTHING_SAVED}`,
  replaced: `A source of this name was replaced while you edited. Review again. ${NOTHING_SAVED}`,
  retiring: `A source of this name is being retired. Try again when it is gone. ${NOTHING_SAVED}`,
  upgrading: `The server is upgrading and cannot take an assignment yet. Try again in a few minutes. ${NOTHING_SAVED}`,
  widens: (copies: number, readers: number, noun: PlaceNoun) =>
    `${copies.toLocaleString("en-US")} ${copies === 1 ? "copy becomes" : "copies become"} readable by every reader of this ${noun}: ${readers.toLocaleString("en-US")} ${readers === 1 ? "person" : "people"} through grants on it${noun === "collection" ? " and the collections above it" : ""}.`,
  narrows: "Copies stop being shown to every reader now; each document is sent again with its list.",
  losesReach: (subjects: readonly string[], more: boolean) =>
    `Loses reach: ${subjects.length ? subjects.join(", ") : "no grant subject you can see"}${more ? " and others you cannot see" : ""}. Each then reads only the items whose list names them.`,
  decisionsKept: (n: number) =>
    `${n.toLocaleString("en-US")} ${n === 1 ? "decision" : "decisions"} that people confirmed, pinned or recorded an outcome for ${n === 1 ? "is" : "are"} kept.`,
  // A count of 0 is left out; the caller asks for none when both are 0.
  decisionsSwitch: (move: number, retire: number, noun: PlaceNoun) =>
    `${[
      move === 0
        ? ""
        : move === 1
          ? `1 decision a person confirmed moves into the ${noun} with its id`
          : `${move.toLocaleString("en-US")} decisions people confirmed move into the ${noun} with their ids`,
      retire === 0
        ? ""
        : `${retire === 1 ? "1 unreviewed decision is removed" : `${retire.toLocaleString("en-US")} unreviewed decisions are removed`} and mined again from the ${noun}'s copies`,
    ]
      .filter(Boolean)
      .join("; ")}.`,
  reviewChanged: "What the change does has changed since its review. Check this review, then confirm again.",
  affected: (total: number) =>
    total === 1
      ? "1 kept decision has a version that moves or is stated again. Versions only this source's documents support move to a decision only each document's readers see; those another source supports stay, stated again from its words where a document gave them."
      : `${total.toLocaleString("en-US")} kept decisions have a version that moves or is stated again. Versions only this source's documents support move to decisions only each document's readers see; those another source supports stay, stated again from its words where a document gave them.`,
  affectedVersions: (moving: number, staying: number, rederived: number) =>
    `${moving === 1 ? "1 version moves" : `${moving.toLocaleString("en-US")} versions move`}, ${staying === 1 ? "1 stays" : `${staying.toLocaleString("en-US")} stay`}${rederived ? ` (${rederived.toLocaleString("en-US")} stated again)` : ""}.`,
  affectedMore: (more: number) =>
    `…and ${more.toLocaleString("en-US")} more kept ${more === 1 ? "decision" : "decisions"} whose versions move or are stated again.`,
} as const;

/** One value a source's documents hold aside (`knowledge.source.held`). */
export interface HeldItem {
  item_id: string;
  source_uri: string;
  title: string;
  kind: string;
  revision: number;
  chunk_idx: number;
  /** The text around the value: its placeholder, every other credential masked. */
  preview: string;
  held_at: string;
}

/** A `knowledge.source.held` answer: a list's page, or a release's or a purge's result. */
export interface HeldAnswer {
  items: HeldItem[];
  next_cursor: string;
  item_id: string;
  state: "" | "released" | "purged";
  /** The document was rewritten now; false: its next write applies the decision. */
  rewritten: boolean;
  revision: number;
}

/** The toast after a release or a purge. */
export function heldDoneWords(out: HeldAnswer): string {
  const done = out.state === "purged" ? "Purged" : "Released";
  return out.rewritten ? `${done} as revision ${out.revision}` : `${done}; the next write of this document applies it`;
}

/** The link of a source row's held values: "Held (N)", "Held (200+)" past a page. */
export function heldLinkText(n: number): string {
  return n > 200 ? "Held (200+)" : `Held (${n})`;
}
