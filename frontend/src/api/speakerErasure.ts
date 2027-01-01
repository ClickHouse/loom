// The speaker erasure client: where one person's words and items are across sources, and
// what an erasure of them would change. Imported by path, so it loads with the Erasures tab and
// not at boot. Types mirror `server/erasure/api/models_speaker.py`.
import { post } from "../api";
import type { AddedRowsPage } from "../lib/addedRows";
import { utcDay } from "../lib/format";

export type MatchBasis = "email" | "uid" | "slack_id" | "name_only";

export type UncheckedReason =
  | "no_participant_emails"
  | "no_participants_stored"
  | "slack_email_scope_missing"
  | "slack_unreachable"
  | "names_only"
  | "directory_unreadable"
  | "no_author_ids"
  | "edits_unattributed";

/** How a matched upstream id was found: stored beside an email or held on a participant
 *  whose stored identity holds its person key, by a code-host, tracker or wiki source's
 *  user directory under an email, by the chat workspace's lookup of an email, or given. */
export type MatchStep = "email" | "directory" | "slack_id" | "supplied";

/** What the person is to a document: a speaker of a meeting or chat, the author of a
 *  written item's body, a commenter on it, or a participant with no turn of their own. */
export type DocRole = "authored" | "commented" | "spoke" | "participant";

export type CodeRowKind = "change" | "review_comment" | "issue" | "read_back";

export interface SpeakerIdentifiers {
  emails: string[];
  slack_user_ids: string[];
  speaker_names: string[];
  /** KIND:ID accounts (github:octo, github:id:<number>, linear:<user id>, notion:<user id>);
   *  sent only when there is one. */
  upstream_ids?: string[];
  /** Slack member IDs the preview found from an email that are not this person's: they
   *  match no document, though one that stores the email beside them still matches by the
   *  email; sent only when there is one. */
  left_out_slack_user_ids?: string[];
}

/** namespace -> address -> what the field holds for that document. */
export type PerDocument<T> = Record<string, Record<string, T>>;

export interface SpeakerPreviewBody {
  /** Names, or `["*"]` alone for every namespace with meetings, chats or the person's change
   *  history (org admins). */
  namespaces: string[];
  identifiers: SpeakerIdentifiers;
  /** The speaker names to erase per document; `[]` leaves the document out, and a document
   *  not named erases every name matched in it. */
  selection?: PerDocument<string[]>;
  /** An earlier answer's `turn_sha256s`, which the answer's `changes` compare with. */
  earlier?: PerDocument<string[]>;
  earlier_revisions?: PerDocument<number>;
  /** An earlier answer's `preview_id`: the pages are added to its record, or its added rows
   *  listed from `added_cursor`, without previewing again; sent with the same identifiers. */
  preview_id?: string;
  /** Pages of the rows the identifier search found, at most `MAX_ADDED_PAGES` a call. */
  added_rows?: AddedRowsPage[];
  added_cursor?: string;
  /** A completed person erasure's id: its namespaces previewed again, carrying its added
   *  rows and their leave-outs. */
  from_erasure?: string;
  /** `carried_next`'s cursor: the erasure's next added rows carried into `preview_id`'s
   *  record. */
  carried_cursor?: string;
}

/** The `added_rows` pages one preview call takes. */
export const MAX_ADDED_PAGES = 20;

export interface SpeakerPreviewDocument {
  source_uri: string;
  title: string;
  item_time: string | null;
  item_type: string;
  source_name: string;
  revision: number;
  /** Every label matched. */
  matched_names: string[];
  /** The labels an erasure removes; `[]` when the document is left out. */
  selected_names: string[];
  match_basis: MatchBasis;
  turns: number;
  turn_sha256s: string[];
  participant_only: boolean;
  on_hold: boolean;
  hold_ids: string[];
  /** Restorable until erased; an erasure purges it whole. */
  deleted: boolean;
  deleted_at: string | null;
  /** Absent from an older server's answer: read as `spoke`. */
  role?: DocRole;
}

export interface SpeakerUnchecked {
  source_name: string;
  /** null where the source's documents are not counted (no_author_ids, directory_unreadable). */
  documents: number | null;
  reason: UncheckedReason;
  hint: string;
}

/** One of the person's upstream ids, in clear for the requester only; every stored record
 *  holds `id_sha256` instead. */
export interface SpeakerMatchedId {
  kind: string;
  id: string;
  id_sha256: string;
  step: MatchStep;
  /** A chat member id's speaker labels in the turns this preview lists. */
  display_names: string[];
  /** The account's name as its source shows it now: a chat member's, or the login or name a
   *  source's user directory holds for an ID it found. */
  current_name: string;
  no_display_name: boolean;
}

/** A row of a repository's change history the person's login wrote. */
export interface SpeakerCodeRow {
  repository: string;
  number: number;
  row_kind: CodeRowKind;
  time: string | null;
}

/** The copies a namespace's per-item sources keep in a mirror, answered whether or not the
 *  person has items there; a person erasure erases the person's words there too unless its
 *  request leaves the mirror. */
export interface SpeakerMirrorLine {
  code: string;
  sources: string[];
  /** Of `sources`, those no longer at `mirrored` access, whose copies the switch is
   *  retiring; absent from an older server's answer. */
  retiring?: string[];
  /** The person's live documents there: with auth off only. */
  count: number | null;
  /** The rows derived from the person's items behind this mirror that this preview does
   *  not list: for a platform admin only, absent from an older server's answer. */
  derived?: number | null;
}

export interface SpeakerResolved {
  email: string;
  /** The workspace whose lookup found them; "" for the IDs only a stored chat holds beside
   *  the email or on a participant whose stored identity holds its person key, which
   *  `matched_ids` also answers. */
  workspace: string;
  member_ids: string[];
}

export interface SpeakerNameSuggestion {
  label: string;
  sources: { name: string; items: number }[];
  sample_turn: string;
  /** The user ID its sampled participant holds, as `upstream_ids` takes it ("" for none);
   *  absent from an older server's answer. */
  upstream_id?: string;
}

export interface SpeakerTitle {
  source_uri: string;
  title: string;
  matched_text: string;
  /** false for Slack: Slack owns the channel name. */
  can_retitle: boolean;
  decisions_citing: number;
}

export interface SpeakerQuotingDecision {
  memory_id: string;
  namespace: string;
  memory_key: string;
  outcome: string;
  frozen: boolean;
  frozen_by: string;
  source_uri: string;
  /** Kept: only its earlier versions or pending proposals quote the person (absent from a
   *  server a release behind). */
  scrub_only?: boolean;
  /** Kept whatever it quotes: another writer than the decision extractor holds it. Without
   *  `scrub_only` its current version still quotes the person (absent from a server a
   *  release behind). */
  kept?: boolean;
}

export interface SpeakerNamingDecision {
  memory_id: string;
  namespace: string;
  outcome: string;
  /** A stored record or a pending proposal links the person as owner or decision maker
   *  (absent from a server a release behind). */
  by_field?: boolean;
  /** Kept whatever the naming option asks: another writer than the decision extractor
   *  holds it (absent from a server a release behind). */
  kept?: boolean;
}

/** A document, memory or shadow row built from the person's items, found through the
 *  `derived_from` link or edge it records. */
export interface SpeakerDerivedRow {
  kind: "document" | "memory" | "shadow";
  /** Where it is served from: a shadow row's target namespace. */
  namespace: string;
  /** A document's address, or a memory's key. */
  key: string;
  memory_id: string;
  /** `quotes`: it holds a run of the person's words from one of its sources; `names`: it
   *  names them and quotes none. */
  basis: "quotes" | "names";
  /** The relation and the item address it names. */
  path: string;
  /** A document's title or a memory's value, cut to 200 characters. */
  summary: string;
}

/** A decision, document, memory or shadow row an earlier erasure of the person left
 *  outside its reach; this preview's confirmation judges it where its reach holds it. */
export interface SpeakerOutsideRow {
  kind: "decision" | "document" | "memory" | "shadow";
  /** Where it is served from: a shadow row's target namespace. */
  namespace: string;
  /** A decision's or memory's key, or a document's address. */
  key: string;
  /** A decision's, memory's or shadow row's agent, user and session, which with its
   *  namespace and key name it; empty for a document. */
  agent: string;
  user_id: string;
  session_id: string;
  /** `quotes`: it quoted the person's words when it was left; `names`: it named them. */
  basis: "quotes" | "names";
}

/** What an erasure does with a row added from the identifier search, as a preview labels it. */
export type AddedLabel =
  | "covered_by_selection"
  | "matched_item"
  | "matched_name_only"
  | "not_erased_outside"
  | "head_kept"
  | "erased_whole";

/** How a line writes the person: an identifier (an email, a login or a raw mention), a
 *  mention of a display name, or a name. */
export type FormKind = "identifier" | "display_name" | "name";

/** A row the requester added from the identifier search, as the preview record keeps it. */
export interface SpeakerAddedRow {
  namespace: string;
  /** A document's address, or a memory's id. */
  key: string;
  kind: "document" | "memory";
  label: AddedLabel;
  /** The label's fixed words, the same on every client. */
  words: string;
  /** Whether the erasure changes the row by its label: leaving out any other row changes
   *  nothing, as a covered row goes or stays with the preview's own selection. */
  erases: boolean;
  synced: boolean;
  held: boolean;
  repo_file: boolean;
  /** In a namespace the preview did not search: the answer's `not_searched_line` applies. */
  not_searched: boolean;
  /** The lines that name the person, read from its current text now; `line` counts from 1,
   *  `kind` is how the line writes the person. */
  lines: { line: number; text: string; kind: FormKind }[];
  lines_gone: number;
  /** What the row says of its lines that matched and are gone from its current text, the
   *  same words on every client; "" when none is gone. */
  gone_line: string;
  /** A high-sensitivity memory, listed without its value. */
  value_withheld: boolean;
}

/** A key a call did not add, with why in the same words on every client. */
export interface SpeakerAddedUnrecorded {
  /** "" for a memory id sent with no namespace. */
  namespace: string;
  key: string;
  reason: string;
  words: string;
}

export interface SpeakerPreviewNamespace {
  namespace: string;
  documents: SpeakerPreviewDocument[];
  documents_more: number;
  unchecked: SpeakerUnchecked[];
  resolved: SpeakerResolved[];
  name_suggestions: SpeakerNameSuggestion[];
  titles_naming: SpeakerTitle[];
  held: { source_uri: string; hold_ids: string[] }[];
  decisions_quoting: SpeakerQuotingDecision[];
  decisions_naming: SpeakerNamingDecision[];
  /** Decisions quoting the person in namespaces the caller does not administer: counted only. */
  decisions_outside_scope: number;
  mentions: number;
  changes: string[];
  // The fields below are absent from an older server's answer during an upgrade.
  /** Decisions in namespaces the caller administers that are not listed: counted only. */
  decisions_more?: number;
  matched_ids?: SpeakerMatchedId[];
  /** Newest first; past 1,000 the rest are counted in `code_rows_more`. */
  code_rows?: SpeakerCodeRow[];
  code_rows_more?: number;
  mirrors?: SpeakerMirrorLine[];
  /** Derived rows that quote or name the person, within the erasure's reach and where the
   *  caller may read them; at most 500 of each kind, each listed once across the blocks. */
  derived_rows?: SpeakerDerivedRow[];
  /** Derived rows within the erasure's reach that are not listed: past the 500 of their
   *  kind, or where the caller may not read them. */
  derived_more?: number;
  /** Derived rows that quote or name the person outside the erasure's reach. */
  derived_outside_scope?: number;
}

export interface SpeakerPreview {
  namespaces: SpeakerPreviewNamespace[];
  /** The record of what the preview listed, which the server keeps for 90 days and the
   *  request names. */
  preview_id: string;
  /** The hash the request sends: "" on a call that only lists a later page of the added
   *  rows, whose earlier call answered it. */
  preview_sha256: string;
  /** Nothing matched and something could not be checked: an unchecked line, a namespace
   *  left unsearched, or a mirror line whose count the caller may not see. */
  leads_with_unchecked: boolean;
  as_of: string;
  truncated: boolean;
  /** Left unsearched: past the deadline, past the 500 namespaces of `["*"]`, holding more
   *  chat member IDs stored beside the person's emails than one read answers a namespace,
   *  holding more than 100 accounts whose identity names the person's email (a shared address),
   *  holding more documents waiting for delivery to ClickHouse than one read lists,
   *  holding a mirror past the 200 whose copies one preview counts, or
   *  whose chat member IDs, or other upstream IDs, would take the person's past the 20 of
   *  a kind an erasure request takes. */
  unchecked_namespaces: string[];
  /** Every form a text may name the person by, emails then ids then names; absent from an
   *  older server's answer during an upgrade. */
  search_forms?: string[];
  /** How an erasure judges derived rows: the same words on every preview and receipt;
   *  absent from an older server's answer. */
  derived_line?: string;
  /** What the caller's confirmation reaches of the decisions and derived rows counted
   *  outside its reach: `org` (an org-wide admin's) every one, those it can't read
   *  included; `scope` only those in the namespaces it names. Absent from an older
   *  server's answer. */
  decisions_reach?: "org" | "scope";
  /** The rows earlier erasures of the person left outside their reach, where the caller
   *  administers (a shadow row only where it reads every namespace of its label), at
   *  most 500; the rest counted in `outside_rows_more`. Absent from an older server's
   *  answer. */
  outside_rows?: SpeakerOutsideRow[];
  outside_rows_more?: number;
  /** Who erases a copy an erasure leaves outside its reach: the same words on every
   *  preview and receipt. */
  outside_line?: string;
  // The fields below are absent from an older server's answer during an upgrade.
  /** True on a call with `preview_id`: the added rows and, unless it only lists a later
   *  page, the hash; the earlier answer's namespaces standing. */
  continued?: boolean;
  /** A page of the added rows (500 at most); `added_next` reads the next one. */
  added_rows?: SpeakerAddedRow[];
  added_rows_total?: number;
  added_next?: { op: string; arguments: SpeakerPreviewBody } | null;
  added_unrecorded?: SpeakerAddedUnrecorded[];
  /** NS/KEY of the added rows a completed erasure left, carried by `from_erasure`, of every
   *  row carried so far. */
  added_left_out?: string[];
  /** The call that carries the erasure's next added rows into the record; null once all
   *  are carried. */
  carried_next?: { op: string; arguments: SpeakerPreviewBody } | null;
  not_searched_line?: string;
  follow_up_line?: string;
  /** The inputs this server did not read: an older server names `from_erasure` here. */
  ignored_args?: string[];
  /** What the answer left out, in the server's notes: an added row whose grant could not be
   *  read is answered missing or left out of the list, and noted here. */
  degraded?: string[];
}

/** The op's `client_timeout_s` of 60 s plus a margin for the network. */
export const SPEAKER_PREVIEW_MS = 90_000;

/** Preview one person's words and items. Writes the preview's record (hashes, no text) and
 *  an audit row with the identifiers hashed. */
export function speakerPreview(org: string, body: SpeakerPreviewBody, signal?: AbortSignal): Promise<SpeakerPreview> {
  return post("/v1/erasure.speaker_preview", { org, ...body }, signal);
}

/** What the admin chose against the answer on screen; none of it is in the preview's hash. */
export interface SpeakerErasureChoices {
  /** The identifiers the preview was asked with. */
  identifiers: SpeakerIdentifiers;
  /** `NS/ADDRESS` of the titles the erasure keeps; every other one it may rewrite is rewritten. */
  keepTitles: string[];
  includeNamingDecisions: boolean;
  retitleLater: boolean;
  /** The request's ticket id; never the person's name or email. */
  reference: string;
  requester: string;
  /** The removal request the erasure answers: it takes the request, and resolves it when it
   *  finishes. */
  reportId?: string;
  /** The mirror codes whose copies the erasure leaves; every other mirror line is included. */
  leaveMirrors?: string[];
  /** NS/KEY of the added rows the erasure leaves, besides those the answer carries. */
  addedLeftOut?: string[];
}

/** The `erasure.request` body of a speaker erasure, without `org`. */
export interface ErasureRequestBody {
  scope_type: "speaker";
  scope_value: string;
  requester: string;
  preview_sha256: string;
  reference: string;
  report_id?: string;
}

/** A matched id of this kind is a chat member id the erasure keys. */
export const CHAT_KIND = "slack";

/** Why a preview that matched no identifier erases nothing, as the Python SDK's builder says it. */
export const NO_IDENTIFIER = "this preview names the person by no identifier an erasure takes";

function namesAnyone(ids: SpeakerIdentifiers): boolean {
  return (
    (ids.emails ?? []).length +
      (ids.slack_user_ids ?? []).length +
      (ids.speaker_names ?? []).length +
      (ids.upstream_ids ?? []).length >
    0
  );
}

/** Whether an erasure built from `answer` names the person by anything it takes: an email,
 *  a Slack member ID or a name given, or an id the answer matched. An upstream id given
 *  counts only where the answer matched it. */
export function erasable(answer: SpeakerPreview, ids: SpeakerIdentifiers): boolean {
  return (
    namesAnyone({ ...ids, upstream_ids: [] }) ||
    answer.namespaces.some(
      (b) => (b.matched_ids ?? []).length > 0 || (b.resolved ?? []).some((r) => r.member_ids.length > 0),
    )
  );
}

function added(values: string[], more: string[]): string[] {
  const out: string[] = [];
  for (const v of [...values, ...more]) if (!out.includes(v)) out.push(v);
  return out;
}

/** The request that erases what a speaker preview answered: the rules of the Python SDK's
 *  `speaker_request_from_preview`, kept equal by `speakerPreview.fixture.json`. The scope
 *  names the preview's record and the namespaces the answer checked; its selection holds
 *  only the edits, each listed document whose selected names are not all its matched
 *  names ([] leaves it out), so the body never grows with the person's documents; and a
 *  choice per title it may rewrite (a Slack channel's name is never sent). Each matched
 *  chat member id joins `slack_user_ids`, as it keyed every block the request names; one
 *  the preview left out is matched in no block. Each other matched id (a code-host login,
 *  or a code-host, tracker or wiki user id) joins `upstream_ids` as `KIND:ID`: the erasure
 *  strips the change-history rows a login wrote, erases the items a user id keys, and
 *  keeps both out of later syncs. Each mirror line is included (`mirrors`), its copies
 *  erased too, unless `leaveMirrors` names its code. An added row the answer or the
 *  choices leave out is named in `added_left_out`; every other one is erased by its label.
 *  Leaving out a row the answer marks as not `erases` changes nothing: a covered
 *  document is left out of the preview's selection, then previewed again. Throws for a
 *  kept title or a left mirror the answer does not list, and for a preview that names no
 *  identifier. */
export function speakerRequestFromPreview(answer: SpeakerPreview, choices: SpeakerErasureChoices): ErasureRequestBody {
  const identifiers: SpeakerIdentifiers = {
    emails: added(choices.identifiers.emails ?? [], []),
    slack_user_ids: added(choices.identifiers.slack_user_ids ?? [], []),
    speaker_names: added(choices.identifiers.speaker_names ?? [], []),
  };
  const namespaces: string[] = [];
  const selection: PerDocument<string[]> = {};
  const titles: PerDocument<"keep" | "retitle"> = {};
  const listed = new Set<string>();
  const leave = choices.leaveMirrors ?? [];
  let upstream: string[] = [];
  const mirrors: Record<string, "include" | "leave"> = {};
  for (const block of answer.namespaces) {
    const ns = block.namespace;
    namespaces.push(ns);
    for (const r of block.resolved ?? []) {
      identifiers.slack_user_ids = added(identifiers.slack_user_ids, r.member_ids ?? []);
    }
    const matched = block.matched_ids ?? [];
    const chat = matched.filter((m) => m.kind === CHAT_KIND).map((m) => m.id);
    identifiers.slack_user_ids = added(identifiers.slack_user_ids, chat);
    upstream = added(
      upstream,
      matched.filter((m) => m.kind !== CHAT_KIND).map((m) => `${m.kind}:${m.id}`),
    );
    for (const line of block.mirrors ?? []) mirrors[line.code] = leave.includes(line.code) ? "leave" : "include";
    for (const d of block.documents ?? []) {
      const names = [...(d.selected_names ?? [])];
      const chosen = new Set(names);
      const matched = new Set(d.matched_names ?? []);
      const same = chosen.size === matched.size && [...chosen].every((n) => matched.has(n));
      if (!same) (selection[ns] ??= {})[d.source_uri] = names;
    }
    for (const t of block.titles_naming ?? []) {
      const token = `${ns}/${t.source_uri}`;
      listed.add(token);
      if (t.can_retitle) (titles[ns] ??= {})[t.source_uri] = choices.keepTitles.includes(token) ? "keep" : "retitle";
    }
  }
  for (const token of choices.keepTitles) {
    if (!listed.has(token)) throw new Error(`keep_titles names no title of this preview: ${token}`);
  }
  for (const code of leave) {
    if (!(code in mirrors)) throw new Error(`leave_mirrors names no mirror line of this preview: ${code}`);
  }
  if (upstream.length > 0) identifiers.upstream_ids = upstream;
  if (!namesAnyone(identifiers)) throw new Error(NO_IDENTIFIER);
  const codes = Object.keys(mirrors).sort();
  const addedLeftOut = added(answer.added_left_out ?? [], choices.addedLeftOut ?? []);
  const scope = {
    preview_id: answer.preview_id ?? "",
    namespaces,
    identifiers,
    selection,
    titles,
    // Sorted by code, and only when there is one, as the Python SDK sends it.
    ...(codes.length > 0 ? { mirrors: Object.fromEntries(codes.map((c) => [c, mirrors[c]])) } : {}),
    include_naming_decisions: choices.includeNamingDecisions,
    retitle_later: choices.retitleLater,
    // Only when there are any, as the Python SDK sends it.
    ...(addedLeftOut.length > 0 ? { added_left_out: addedLeftOut } : {}),
  };
  return {
    scope_type: "speaker",
    scope_value: JSON.stringify(scope),
    requester: choices.requester,
    preview_sha256: answer.preview_sha256 ?? "",
    reference: choices.reference,
    // Only when one is named, as the Python SDK sends it.
    ...(choices.reportId ? { report_id: choices.reportId } : {}),
  };
}

export interface ErasureStarted {
  erasure_id: string;
  status: string;
}

/** Start the erasure a speaker preview answered; it runs on, and shows as in progress. */
export function requestSpeakerErasure(org: string, body: ErasureRequestBody): Promise<ErasureStarted> {
  return post("/v1/erasure.request", { org, ...body });
}

/** "1 decision", "2,400 decisions". */
export function count(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

/** A speaker scope as a line reads it: how many identifiers name the person, since the
 *  record holds only their hashes. "a person (2 emails, 1 name)". */
export function speakerScopeText(scopeValue: string): string {
  try {
    const parsed = JSON.parse(scopeValue) as { identifiers?: Record<string, unknown> };
    return personText(parsed.identifiers ?? {});
  } catch {
    return "a person";
  }
}

/** How many identifiers of each kind name a person: "a person (1 email, 1 name)". */
export function personText(ids: Record<string, unknown>): string {
  const n = (k: string) => (typeof ids[k] === "number" ? (ids[k] as number) : 0);
  const parts = [
    n("emails") ? count(n("emails"), "email", "emails") : "",
    n("slack_user_ids") ? count(n("slack_user_ids"), "Slack ID", "Slack IDs") : "",
    n("upstream_ids") ? count(n("upstream_ids"), "account", "accounts") : "",
    n("speaker_names") ? count(n("speaker_names"), "name", "names") : "",
  ].filter(Boolean);
  return parts.length ? `a person (${parts.join(", ")})` : "a person";
}

/** The namespaces a speaker scope's summary names; none for one it cannot read. */
export function speakerScopeNamespaces(scopeValue: string): string[] {
  try {
    const parsed = JSON.parse(scopeValue) as { namespaces?: unknown };
    const names = Array.isArray(parsed.namespaces) ? (parsed.namespaces as unknown[]) : [];
    return names.filter((n): n is string => typeof n === "string");
  } catch {
    return [];
  }
}

/** A speaker erasure's counts in one line: "22 documents, 312 turns, 9 decisions", with
 *  ", 2 decisions kept with this person removed" and ", 3 derived records" after them when
 *  it changed or erased any. */
export function speakerCountsText(r: {
  documents_rewritten?: number | null;
  turns_removed?: number | null;
  decisions_purged?: number | null;
  decisions_person_removed?: number | null;
  derived_erased?: Record<string, number> | null;
}): string {
  const derived = Object.values(r.derived_erased ?? {}).reduce((sum, n) => sum + n, 0);
  const removed = r.decisions_person_removed ?? 0;
  return [
    count(r.documents_rewritten ?? 0, "document", "documents"),
    count(r.turns_removed ?? 0, "turn", "turns"),
    count(r.decisions_purged ?? 0, "decision", "decisions"),
    ...(removed > 0
      ? [count(removed, "decision kept with this person removed", "decisions kept with this person removed")]
      : []),
    ...(derived > 0 ? [count(derived, "derived record", "derived records")] : []),
  ].join(", ");
}

/** What a words-kept-out entry kept out: "31 turns kept out of 4 documents since Dec 3,
 *  2026, last Dec 9, 2026", with "and 2 comments out of change history" after the
 *  documents when it kept change-history comments out, then the documents it keeps out
 *  whole when it keeps any or the server could not count them. */
export function keptOutText(e: SuppressionEntry): string {
  const comments = e.comments_dropped
    ? ` and ${count(e.comments_dropped, "comment", "comments")} out of change history`
    : "";
  const kept = `${count(e.turns_dropped, "turn", "turns")} kept out of ${count(e.documents_dropped, "document", "documents")}${comments} since ${utcDay(e.created_at)}`;
  const last = e.last_dropped_at ? `${kept}, last ${utcDay(e.last_dropped_at)}` : kept;
  const held = e.documents_held_out;
  return held === null || held ? `${last}; ${heldOutText(held)}` : last;
}

/** A held-out count the server could not read (null): the CLI's list prints the same words
 *  (`HELD_OUT_UNREAD` of the Python SDK; a test holds them equal). */
export const HELD_OUT_UNREAD = "documents kept out whole not counted (the count could not be read)";

/** "K documents kept out whole": the documents an entry keeps out that Loom does not store,
 *  or that they were not counted when the server could not read the count (null). */
export function heldOutText(n: number | null): string {
  if (n === null) return HELD_OUT_UNREAD;
  return `${count(n, "document", "documents")} kept out whole`;
}

/** One erased person's words kept out of a namespace's later syncs: `SuppressionEntryOut`.
 *  It names the person by counts only, never an identifier. */
export interface SuppressionEntry {
  entry_id: string;
  identifiers: {
    emails: number;
    slack_user_ids: number;
    speaker_names: number;
    upstream_ids?: number;
  };
  erasure_id: string;
  reference: string;
  created_at: string;
  /** The erasure's requester for a caller who may read that erasure; "" otherwise, and
   *  once its record is past 90 days. */
  requester: string;
  /** Each document counted once, at its largest drop. */
  turns_dropped: number;
  /** Change-history rows (a change's or an issue's own text, a review comment) written
   *  without their text; not in `documents_dropped`. */
  comments_dropped?: number;
  /** The documents it kept turns out of. */
  documents_dropped: number;
  last_dropped_at: string | null;
  retitle_later: boolean;
  /** The documents it keeps out whole that Loom does not store; null when the count could
   *  not be read (noted in `degraded`). */
  documents_held_out?: number | null;
  /** Written in a namespace its erasure's preview did not search; `limited_line` says what
   *  that means. */
  limited_to_added_rows?: boolean;
  limited_line?: string;
}

export interface SuppressionsPage {
  entries: SuppressionEntry[];
  next_cursor: string | null;
}

/** What `erasure.suppressions_remove` answers, and the dialog says before it runs. */
export const SUPPRESSION_RETURNS =
  "Documents already rewritten stay as they are. Later syncs of meetings and threads that Zoom, Google Drive or Slack still has, and new uploads, will include this person's turns again.";

/** A page of the words kept out in `namespace`, newest first; `personEmail` lists only
 *  that person's entry (the server matches the email's hash). */
export function listSuppressions(
  id: { org: string; namespace: string },
  opts: { limit?: number; cursor?: string | null; personEmail?: string; signal?: AbortSignal } = {},
): Promise<SuppressionsPage> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit ?? 50,
  };
  if (opts.cursor) body["cursor"] = opts.cursor;
  if (opts.personEmail) body["person_email"] = opts.personEmail;
  return post("/v1/erasure.suppressions_list", body, opts.signal);
}

/** What letting one document back in does, asked before it runs: the CLI's prompt prints
 *  the same words (`REMOVE_DIALOG` of the Python SDK; a test holds them equal). */
export const REMOVE_DIALOG =
  "Loom keeps this document out while its source's version holds the erased person's identifiers or names, and stores it again by itself at its next sync once they are gone. Letting it back now stores it at its next sync as it then reads, the person's identifiers and names included, unless another erasure's entry also holds it, which Check a link names. Agree this with your privacy owner first.";

/** A server a release behind refuses the address as the confirmation, removing nothing; the
 *  dialog never resends with the entry id, which there would remove the whole entry. */
export const N1_REMOVE_WORDS = "This server cannot remove one document yet; nothing was removed.";

/** The entry id given as the address, refused before any request: a server a release behind
 *  would take it as the confirmation of a whole-entry Remove. The server's words. */
export const CONFIRM_IS_ENTRY_ID =
  "A one-document Remove is confirmed with the document's address, not the entry id: send the address as confirm. Nothing was removed.";

/** Let later syncs of `namespace` write this person's turns again; `confirm` is the entry id.
 *  With `address`, let only that document back in at its next sync: `confirm` is the
 *  address, never the entry id. */
export function removeSuppression(
  id: { org: string; namespace: string },
  entryId: string,
  confirm: string,
  address?: string,
): Promise<{ removed: boolean; returns: string; address?: string }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    entry_id: entryId,
    confirm,
  };
  if (address !== undefined) body["address"] = address;
  return post("/v1/erasure.suppressions_remove", body);
}
