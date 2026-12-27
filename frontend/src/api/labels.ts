// Labelled outputs: the rows a derived write left hidden behind the namespaces it read,
// listed for whoever answers for them (`governance.labelled_list`), and the declassify that
// removes namespaces from their labels after a dry run (`governance.declassify`). The
// Labelled outputs tab's client, loaded with the tab.
import { post } from "../api";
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
  | "external_content";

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

export interface LabelledListAnswer {
  view: LabelledView;
  namespaces: LabelledNamespace[];
  rows: LabelledRow[];
  counts: LabelledCount[];
  declared: DeclaredRow[];
  external: ExternalCount[];
  next_cursor: string | null;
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
    next_cursor: r.next_cursor ?? null,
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
