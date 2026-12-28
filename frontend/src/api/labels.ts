// Labelled outputs: the rows a derived write left hidden behind the namespaces it read,
// listed for whoever answers for them (`governance.labelled_list`), the declassify that
// removes namespaces from their labels after a dry run (`governance.declassify`), the
// disclosure that publishes a row's restricted items to its target's readers after a
// preview (`memory.update_by_id` or `memory.set` with `disclosure`), the dry run that says
// before a save where it would be stored, and the share of a row kept in its person's own
// scope. Loaded with the screens that call it, never with the shell.
import { post } from "../api";
import { ApiError } from "../lib/errors";
import { NotAppliedError, requireApplied } from "../lib/notApplied";
import type { WorklistEntry } from "./assistant";
import { LABELLED_KIND } from "./reviewWork";

/** A removal that no longer holds, and why (`LapseReason`). */
export interface LapsedEntry {
  namespace: string;
  reason: string;
}

/** A row's label to a reader it is served to: the namespaces a reader must read, whether it
 *  is a person's row, and the removals that no longer hold. Absent from an unlabelled row,
 *  and from a server a release behind. */
export interface LabelView {
  namespaces: string[];
  person_only: boolean;
  lapsed: LapsedEntry[];
  /** The caller may publish the row's restricted items to `disclosure_target`'s readers. */
  can_disclose?: boolean;
  /** Where the row is published: set exactly when `can_disclose` is true. */
  disclosure_target?: string | null;
  /** The row is kept for the caller, who may share it with the readers its items admit. */
  can_share?: boolean;
  /** The row is kept for the caller, who cannot publish it: the caller may ask the people
   *  who could (`memory.publish_request`). */
  can_request_publication?: boolean;
}

/** Where a kept or withheld write is stored (`KeptIn`). */
export interface KeptIn {
  namespace: string;
  user_id: string;
}

/** Why a write drawn from per-item reads is not stored for every reader of its target
 *  (`Withheld`): `kept_in` set for one kept in its writer's own scope, null for a labelled
 *  one whose outside readers could not be counted; `items` only for a caller every item's
 *  list admits. */
export interface Withheld {
  reason: string;
  message: string;
  kept_in: KeptIn | null;
  ways_forward: { route: string; change: string | null; link: string | null }[];
  items: string[] | null;
  /** How many items the write draws on; set with `items`. */
  items_total?: number | null;
}

/** Where a write drawn from restricted items is stored, as its answer, or its dry run's,
 *  says (`PerItemRow`): `withheld` for one kept in its writer's own scope (`kept_in` set) or
 *  labelled for readers that cannot be counted, `withheld_from_readers` for a labelled one
 *  that leaves readers out. Neither for a write no such item draws on, nor from a server a
 *  release behind. */
export interface OutcomeAnswer {
  withheld: Withheld | null;
  withheld_from_readers: number | null;
}

const outcomeOf = (r: Partial<OutcomeAnswer>): OutcomeAnswer => ({
  withheld: r.withheld ?? null,
  withheld_from_readers: r.withheld_from_readers ?? null,
});

/** Where the memory.set write `body` (`memorySetBody`) would be stored: its dry run, which
 *  stores nothing and records no read. */
export async function previewOutcome(body: Record<string, unknown>, signal?: AbortSignal): Promise<OutcomeAnswer> {
  return outcomeOf(await post<Partial<OutcomeAnswer>>("/v1/memory.set", { ...body, dry_run: true }, signal));
}

export type ItemKind = "memory" | "working_memory" | "document";

export interface DeclassifyItem {
  kind: ItemKind;
  id: string;
}

export interface DeclassifyFilter {
  tags?: string[];
  source_class?: string;
  writer?: string;
  run?: string;
  since?: string;
  until?: string;
  lapsed?: boolean;
  lapsed_rule?: string;
}

/** One selection: items, a run ('' for the rows written in no run) or a filter, the
 *  namespaces to drop, and whether it is the dry run. A `reviewed` request marks a run's
 *  Declared complete writes reviewed. */
export interface DeclassifyBody {
  namespace: string;
  items?: DeclassifyItem[];
  run?: string;
  filter?: DeclassifyFilter;
  drop_namespaces?: string[];
  reason?: string;
  reviewed?: boolean;
  dry_run: boolean;
  preview_sha256?: string;
}

export interface DeclassifyAnswer {
  dry_run: boolean;
  count: number;
  titles: { kind: ItemKind; id: string; title: string }[];
  titles_truncated: boolean;
  unreadable: { unreadable_namespaces: number; rows: number }[];
  dropped_namespaces: string[];
  preview_sha256: string;
  declassified: number;
  moved_to_target: number;
}

export type LabelledView =
  | "namespaces"
  | "rows"
  | "removal_lapsed"
  | "target_counts"
  | "declared_complete"
  | "external_content"
  | "disclosures"
  | "requests";

export interface LabelledNamespace {
  namespace: string;
  /** `declassify`: a label namespace whose declassify role the caller holds; the two target
   *  roles: a target it administers, or whose declassify role it holds. */
  role: "declassify" | "target_admin" | "target_declassify";
  /** What waits for the caller's review there: a label namespace's runs of labelled rows, a
   *  target's runs of Declared complete writes; null where nothing can wait. */
  pending: number | null;
}

export interface DerivedItem {
  kind: "memory" | "knowledge";
  namespace: string;
  id: string;
  title: string;
}

export interface LabelledRow {
  kind: ItemKind;
  /** The id `governance.declassify` takes; it never names the row's content. */
  id: string;
  target: string;
  /** Null when the caller does not read every namespace of the label. */
  title: string | null;
  label_namespaces: string[];
  unreadable_namespaces: number;
  lapsed: LapsedEntry[];
  run: string;
  writer: string;
  written_at: string;
  derived_from: DerivedItem[];
  derived_from_unreadable: number;
}

export interface LabelledCount {
  target: string;
  unreadable_rows: number;
  lapsed_rows: number;
}

export interface DeclaredRow {
  kind: ItemKind;
  /** The id `governance.declassify` takes; it never names the row's content. */
  id: string;
  title: string | null;
  writer: string;
  written_at: string;
  /** '' for a write in no run. */
  run: string;
  excluded_namespaces: string[];
  excluded_unreadable: number;
  /** The namespaces of its label whose declassify role the caller holds: what Declassify
   *  drops. */
  declassifiable: string[];
}

export interface ExternalCount {
  writer: string;
  day: string;
  writes: number;
}

/** One disclosure published to a target: its items by id and title only for a viewer every
 *  item's list admits, else their sources by name, each with a count. */
export interface DisclosureRow {
  memory_id: string;
  /** The kept or labelled row it was published from; '' for a new write. */
  from_memory_id: string;
  op: string;
  person: string;
  disclosed_at: string;
  item_count: number;
  items: { id: string; title: string }[] | null;
  sources: { source: string; count: number }[];
}

/** An open publication request naming the caller, which the caller can still publish. */
export interface PublicationRequestRow {
  request_id: string;
  memory_id: string;
  /** The row's key. */
  title: string;
  target: string;
  /** The row's person, who asked. */
  requester: string;
  opened_at: string;
  items: string[];
  /** The namespaces its label also names, which publishing keeps. */
  keeps: string[];
}

export interface LabelledListAnswer {
  view: LabelledView;
  namespaces: LabelledNamespace[];
  rows: LabelledRow[];
  counts: LabelledCount[];
  declared: DeclaredRow[];
  external: ExternalCount[];
  disclosures: DisclosureRow[];
  requests: PublicationRequestRow[];
  next_cursor: string | null;
  /** What the page left out, in the server's own notes. */
  degraded: string[];
}

type Scope = { org: string; namespace: string };

/** The days back the declared lists read: the window the worklist counts a run in and a
 *  reviewed confirm marks, the server's furthest. */
export const LISTS_DAYS = 90;
const DAY_MS = 86_400_000;

/** A declared list's `since`, `LISTS_DAYS` back from now. Taken once per list: its cursor
 *  is bound to the `since` of its first page, so every later page sends the same one. */
export const listsSince = (): string => new Date(Date.now() - LISTS_DAYS * DAY_MS).toISOString();

/** One page of a labelled list. `namespace` is the label namespace for `rows` and
 *  `removal_lapsed`, the page's namespace for `namespaces`, and the target for the others;
 *  `since` bounds the declared views (`listsSince`). */
export async function labelledList(
  scope: Scope,
  view: LabelledView,
  opts: { since?: string; cursor?: string | null; writer?: string; day?: string; signal?: AbortSignal } = {},
): Promise<LabelledListAnswer> {
  const r = await post<Partial<LabelledListAnswer>>(
    "/v1/governance.labelled_list",
    {
      org: scope.org,
      namespace: scope.namespace,
      view,
      ...(opts.since ? { since: opts.since } : {}),
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
      ...(opts.writer !== undefined && opts.day !== undefined ? { writer: opts.writer, day: opts.day } : {}),
    },
    opts.signal,
  );
  return {
    view,
    namespaces: r.namespaces ?? [],
    rows: r.rows ?? [],
    counts: r.counts ?? [],
    declared: r.declared ?? [],
    external: r.external ?? [],
    disclosures: r.disclosures ?? [],
    requests: r.requests ?? [],
    next_cursor: r.next_cursor ?? null,
    degraded: r.degraded ?? [],
  };
}

/** The labelled outputs that wait for the caller's review, as the badge counts them: one
 *  page of the namespace's worklist entries of that kind. */
export async function labelledWaiting(scope: Scope, signal?: AbortSignal): Promise<WorklistEntry[]> {
  const r = await post<{ entries?: WorklistEntry[] }>(
    "/v1/namespace.worklist",
    { org: scope.org, namespace: scope.namespace, kinds: [LABELLED_KIND], limit: 50 },
    signal,
  );
  return (r.entries ?? []).filter((e) => e.kind === LABELLED_KIND);
}

/** A dry run, or the confirm of one with its `preview_sha256`. */
export async function declassify(org: string, body: DeclassifyBody): Promise<DeclassifyAnswer> {
  const r = await post<Partial<DeclassifyAnswer>>("/v1/governance.declassify", { org, ...body });
  return {
    dry_run: r.dry_run ?? body.dry_run,
    count: r.count ?? 0,
    titles: r.titles ?? [],
    titles_truncated: r.titles_truncated === true,
    unreadable: r.unreadable ?? [],
    dropped_namespaces: r.dropped_namespaces ?? [],
    preview_sha256: r.preview_sha256 ?? "",
    declassified: r.declassified ?? 0,
    moved_to_target: r.moved_to_target ?? 0,
  };
}

/** A disclosure's preview, as the server fills it: every restricted item the row carries,
 *  how many people read the target and how many of them would read the row for the first
 *  time; neither count when the target has more readers than the server counts
 *  (`readers_over`). */
export interface DisclosurePreview {
  items: string[];
  item_count: number;
  target_readers: number | null;
  newly_reading: number | null;
  readers_over: number | null;
  preview_sha256: string;
}

interface DisclosureReply {
  updated?: boolean;
  disclosure_preview?: Partial<DisclosurePreview> | null;
  ignored_args?: string[] | null;
}

const UPDATE_BY_ID = "memory.update_by_id";
const SET = "memory.set";
const DISCLOSURE_WORDS = {
  labels: { disclosure: "publishing", dry_run: "the preview", preview_sha256: "the confirm" },
};
const SHARE_WORDS = { governance: true, labels: { per_item_outcome: "sharing", dry_run: "the count" } };

/** What the dialog says when the row is gone, or the caller no longer reads it. */
export const DISCLOSURE_GONE = "This memory is gone; nothing was published.";

/** The preview of publishing the row `memoryId` to `target`, the row's own target as its label
 *  view names it: the server fills the items and stores nothing. A row the server answers as
 *  missing throws `DISCLOSURE_GONE`; a server that does not publish throws the not-applied
 *  error. */
export async function previewDisclosure(org: string, memoryId: string, target: string): Promise<DisclosurePreview> {
  const sent = ["disclosure", "dry_run"];
  const r = requireApplied(
    UPDATE_BY_ID,
    await post<DisclosureReply>(`/v1/${UPDATE_BY_ID}`, {
      org,
      memory_id: memoryId,
      disclosure: { target },
      dry_run: true,
    }),
    sent,
    { governance: true, ...DISCLOSURE_WORDS },
  );
  const p = r.disclosure_preview;
  if (!p?.preview_sha256) {
    // A missing row answers `updated: false` and no preview, naming nothing as ignored.
    if (r.updated === false) throw new Error(DISCLOSURE_GONE);
    throw new NotAppliedError(UPDATE_BY_ID, ["disclosure"], { governance: true, ...DISCLOSURE_WORDS });
  }
  return previewOf(p, p.preview_sha256);
}

/** The preview `p` the server filled, its hash `sha` checked present. */
function previewOf(p: Partial<DisclosurePreview>, sha: string): DisclosurePreview {
  return {
    items: p.items ?? [],
    item_count: p.item_count ?? p.items?.length ?? 0,
    target_readers: p.target_readers ?? null,
    newly_reading: p.newly_reading ?? null,
    readers_over: p.readers_over ?? null,
    preview_sha256: sha,
  };
}

/** The confirm of `preview`: the same call with every item it named and its hash. True once
 *  the row is published; false for a row that is gone. */
export async function confirmDisclosure(
  org: string,
  memoryId: string,
  target: string,
  preview: DisclosurePreview,
): Promise<boolean> {
  const r = requireApplied(
    UPDATE_BY_ID,
    await post<DisclosureReply>(`/v1/${UPDATE_BY_ID}`, {
      org,
      memory_id: memoryId,
      disclosure: { target, disclose_items: preview.items },
      preview_sha256: preview.preview_sha256,
    }),
    ["disclosure", "preview_sha256"],
    { governance: true, ...DISCLOSURE_WORDS },
  );
  return r.updated !== false;
}

/** The preview of publishing the new memory.set write `body` (`memorySetBody`) to every
 *  reader of its own namespace: the server fills the items the write would carry and stores
 *  nothing. A person who could not complete the disclosure is refused 403
 *  `disclosure_not_allowed` (`cannotDisclose`); a server that does not publish names
 *  `disclosure` as ignored. */
export async function previewWriteDisclosure(
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<DisclosurePreview> {
  const sent = { ...body, disclosure: { target: body.namespace }, dry_run: true };
  const r = requireApplied(SET, await post<DisclosureReply>(`/v1/${SET}`, sent, signal), ["disclosure"], {
    governance: true,
    ...DISCLOSURE_WORDS,
  });
  const p = r.disclosure_preview;
  if (!p?.preview_sha256) throw new NotAppliedError(SET, ["disclosure"], { governance: true, ...DISCLOSURE_WORDS });
  return previewOf(p, p.preview_sha256);
}

/** The confirm of `preview`: the write `body` stored in its namespace without the items it
 *  named, with every one of them and the preview's hash. Answers the version it stored. */
export async function confirmWriteDisclosure(
  body: Record<string, unknown>,
  preview: DisclosurePreview,
): Promise<number> {
  const sent = {
    ...body,
    disclosure: { target: body.namespace, disclose_items: preview.items },
    preview_sha256: preview.preview_sha256,
  };
  const r = await post<DisclosureReply & { version: number }>(`/v1/${SET}`, sent);
  return requireApplied(SET, r, ["disclosure", "preview_sha256"], { governance: true, ...DISCLOSURE_WORDS }).version;
}

/** Whether `e` refuses a disclosure to a person who could not complete it: no declassify role
 *  on an item's collection, an item's list that leaves them out, no writer grant on the
 *  target, or no dashboard sign-in session. */
export const cannotDisclose = (e: unknown): boolean =>
  e instanceof ApiError && e.status === 403 && e.detail.reason === "disclosure_not_allowed";

/** The share of the row `memoryId`, kept in the caller's own scope, with the readers of its
 *  target that every item's list admits, or with `dryRun` its count, storing nothing: then
 *  `dry_run` is true, and false for a row the caller does not share, as `updated` is for the
 *  share itself. A server that does not share names the fields as ignored, or refuses the
 *  dry run. */
export async function shareKept(
  org: string,
  memoryId: string,
  dryRun: boolean,
  signal?: AbortSignal,
): Promise<OutcomeAnswer & { updated: boolean; dry_run: boolean }> {
  const body = { org, memory_id: memoryId, per_item_outcome: "labelled", ...(dryRun ? { dry_run: true } : {}) };
  const sent = dryRun ? ["per_item_outcome", "dry_run"] : ["per_item_outcome"];
  const r = requireApplied(
    UPDATE_BY_ID,
    await post<Partial<OutcomeAnswer> & { updated?: boolean; dry_run?: boolean; ignored_args?: string[] | null }>(
      `/v1/${UPDATE_BY_ID}`,
      body,
      signal,
    ),
    sent,
    SHARE_WORDS,
  );
  return { ...outcomeOf(r), updated: r.updated === true, dry_run: r.dry_run === true };
}
