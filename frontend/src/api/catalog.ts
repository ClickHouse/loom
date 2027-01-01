// The `knowledge.catalog` client: each source's card, read by the Library's Catalogue tab,
// a source's Overview, the Edit card dialog and a repository's Markdown documents form on
// the Code page. Imported by path, not through the `api.ts` barrel, so only those lazy
// chunks carry it.
//
// Each interface mirrors the server model of the same name (server/knowledge/api/
// models_catalog.py) field for field: `tests/unit/test_catalog_wire_fixture.py` compares
// the names, and `catalog.fixture.json`, which that test writes from the server models,
// type-checks against them (`catalog.test.ts`). A code a later server may add (a state, a
// tier, an outcome) is typed `string`, and the dashboard shows one it has no words for as
// itself.
import { post } from "../api";
import type { Identity } from "../api";
import type { KnowledgeSourceProgress, KnowledgeSourceRate } from "../lib/knowledgeSources";
import type { CoverageLeg } from "./skills";

type Scope = Pick<Identity, "org" | "namespace">;

/** The most pages one read follows: a longer catalogue is listed with `loom sources catalog`. */
export const CATALOG_MAX_PAGES = 20; // not a setting: the default reply budget reads a namespace in one page

/** The parts of a card the Catalogue shows, which its read names in `fields`: every part
 *  the server lists but `progress`, which reads every namespace's pass records and no card
 *  shows (tests/unit/test_frontend_card_mirrors.py). A read that names none leaves
 *  `contract` out, since it repeats the mode, words and data sets. */
export const CARD_FIELDS = [
  "items",
  "mode",
  "capabilities",
  "clocks",
  "data_sets",
  "card_lint",
  "lifecycle",
  "pending_notice",
  "rate",
  "cost_30d",
  "contract",
  "probe",
  "mode_advice",
] as const;

/** A read the server answered without the stored card: a blank card in its place would
 *  have a save replace the stored lists, so the reader offers no field. The message is
 *  what the reader shows after its own lead; the name stays "Error", so `humanizeError`
 *  shows the message as it is. */
export class CardUnreadError extends Error {
  constructor() {
    super("Try again.");
  }
}

// The coverage reasons of a catalogue read that left a document set's card unread.
const SET_CARD_UNREAD = new Set(["cards_unread", "sets_unread"]);

export interface WordView {
  declared: boolean;
  proven: boolean;
  proven_at: string | null;
  /** Why it is unproven; "" when proven, and always "" for anyone but an admin. */
  reason: string;
  /** On a proven `person_listing` alone, to every reader: whether each person's listing holds
   *  every item they can open. Null on any other word; an older server sends none. */
  enumeration_complete?: boolean | null;
}

/** A rung of the mode ladder: `none`, `live`, `cache` (with `ttl_s`), `rolling` (with
 *  `days`) or `index`. */
export interface RungView {
  name: string;
  days: number | null;
  ttl_s: number | null;
}

export interface ModeView {
  computed: RungView;
  capability_ceiling: RungView;
  terms_ceiling: RungView;
  admin_choice: RungView | null;
  missing: string[];
}

/** One clock: when its evidence was last seen, the seconds it may lag and its state
 *  (`current`, `behind`, `withheld`, `not_applicable`), judged against that bound. */
export interface ClockView {
  at: string | null;
  bound_s: number;
  state: string;
}

/** The four clocks; a clock the server does not show this caller is null. */
export interface ClocksView {
  content: ClockView | null;
  permissions: ClockView | null;
  discoverability: ClockView | null;
  deletion: ClockView | null;
}

export interface DataSetView {
  name: string;
  mode: ModeView;
}

/** Seconds each clock may lag: the tighter of the spec's (or the deployment's) bound and a
 *  namespace admin's. */
export interface LagBoundsView {
  content_s: number;
  permissions_s: number;
  discoverability_s: number;
  deletion_s: number;
}

/** What the upstream's terms let Loom keep: `allowed`, `bounded` (for `bounded_days`) or
 *  `forbidden`; and whether a mail source stores outside senders' bodies (`allow` or
 *  `deny`), null when the terms do not say, which stores none. */
export interface TermsView {
  storage: string;
  bounded_days: number | null;
  note: string;
  outside_bodies?: "allow" | "deny" | null;
}

/** The stored qualification report of a worker source's spec, to a namespace admin. */
export interface QualificationView {
  stage: string;
  api_version: string;
  ran_at: string;
  /** Whether a run lost a word an earlier run proved under the same spec. */
  requalify: boolean;
}

/** The link template a spec declares, with one `{id}`, and whether its check on the
 *  spec's recorded fixtures passed; a link resolves through it only then. */
export interface LinkPatternView {
  pattern: string;
  proven: boolean;
  proven_at: string | null;
  /** Why the check failed, its rule and fixture file, to a namespace admin; "" otherwise. */
  reason: string;
}

/** A revision of a worker source's spec a namespace admin asked to qualify, to a namespace
 *  admin: its words, link pattern and report, and whether an approval would pass now. */
export interface RevisionView {
  spec_digest: string;
  requested_at: string;
  words: Record<string, WordView>;
  link_pattern: LinkPatternView | null;
  qualification: QualificationView | null;
  approvable: boolean;
  /** `revision_unqualified`, `link_pattern_failed` or `rung_unproven`; "" when approvable. */
  refusal: string;
}

/** A source's contract: its words, bounds, terms, each data set's mode and what reads do
 *  once its deletion clock is past its bound. */
export interface ContractView {
  version: number;
  engine: string;
  spec_digest: string;
  words: Record<string, WordView>;
  lag_bounds: LagBoundsView;
  terms: TermsView;
  credential_mode: string;
  data_sets: DataSetView[];
  /** `flag` shows the clock behind; `withhold` leaves the source's documents out. */
  deletion_lag_action: string;
  qualification: QualificationView | null;
  /** When a namespace admin asked for a qualification no turn has reported on yet. */
  qualify_requested_at: string | null;
  link_pattern: LinkPatternView | null;
  /** The revision of the spec that waits for approval, to a namespace admin. */
  revision: RevisionView | null;
}

export interface CatalogItem {
  key: string;
  name: string;
  /** `full`, or `name_only` for an admin whom a mirrored item's access lists do not admit. */
  visibility: string;
  follow_state: string;
  confirmation: string;
  /** A mirrored item's access listing: `fresh`, `stale` or `unknown`; "" otherwise. */
  listing_state: string;
  description: string | null;
  tags: string[];
  documents: number | null;
  oldest_at: string | null;
  newest_at: string | null;
  content_state: string | null;
}

/** A channel waiting for its notice. */
export interface PendingItem {
  namespace: string;
  source: string;
  item_key: string;
  name: string;
  private: boolean;
  pending_since: string | null;
  age_s: number | null;
}

/** One example's last run: `ok`, `no_hit` (it failed, `reason` saying why) or `unknown`.
 *  `card_rank` is the card's place among the catalogue hits for its question: 0 past the
 *  first ten, null when that search did not rank every card. */
export interface ExampleResult {
  example: number;
  outcome: string;
  reason: string;
  card_rank: number | null;
}

export interface ProbeView {
  ran_at: string;
  failing: boolean;
  examples: ExampleResult[];
  hit_at_1: number | null;
}

/** The read that answers an example's question: an op and its arguments. */
export interface ExpectedCall {
  op: string;
  arguments: Record<string, unknown>;
}

/** What an example's answer must show. */
export interface ExpectedProperty {
  min_hits: number;
  from_source: boolean;
  contains: string | null;
}

/** A question the source answers, which the catalogue runs as a plain reader. */
export interface CardExample {
  query: string;
  tags: string[];
  fields: string[];
  expected_call: ExpectedCall | null;
  expected_property: ExpectedProperty | null;
}

/** A card's archive: `archived` from `archived_on` on, `current` before it; `preferred`
 *  holds only the replacements the caller can read, as `namespace/name`. */
export interface CardLifecycle {
  status: string;
  archived_on: string | null;
  preferred: string[];
}

/** A source's spend over `window_days`, to a namespace admin. */
export interface CostView {
  embedding_usd: number;
  extraction_usd: number;
  /** False on a mirrored source for a namespace admin: its copies' spend is counted for
   *  platform admins alone. */
  includes_mirrors: boolean;
  window_days: number;
}

/** A move of a data set's mode the catalogue advises from its reads, live legs and spend.
 *  `to` is the value an admin sends unchanged as the data set's `modes` entry on
 *  `knowledge.source.update`. */
export interface ModeMove {
  data_set: string;
  current: RungView;
  to: RungView;
  /** Codes: `reads_high`, `latency_over_share`, `rate_limited`, `repeats`, `reads_low`,
   *  `cost_high`, `capped_by_terms`, `capped_by_capability`. */
  reasons: string[];
  /** The figures read, by name; null for anyone but a namespace admin. */
  signals: Record<string, number> | null;
  /** Whether the reader may set the data set's mode. */
  applicable: boolean;
}

/** The moves that apply now, from the figures of the `window_days` before `computed_at`. */
export interface ModeAdvice {
  computed_at: string;
  window_days: number;
  moves: ModeMove[];
}

/** A lint finding on a card's text: `refuse` keeps it from being saved or served, `advise`
 *  does not. */
export interface CardLintFinding {
  rule: string;
  action: string;
  field: string;
  detail: string;
}

/** One parameter of a live operation, as its approved spec declares it. */
export interface LiveParamView {
  name: string;
  /** `string`, `int`, `float`, `bool`, `datetime`, `duration`, `enum`, `array_string` or
   *  `array_int`. */
  type: string;
  required: boolean;
  /** An enum's allowed values. */
  values: string[];
  /** On the first datetime of a pair: the widest span between the two, in seconds. */
  max_range_s: number | null;
  /** The other datetime of a range. */
  pair: string | null;
  description: string;
}

/** An approved live operation, with a `live.query` call that can be sent unchanged. */
export interface LiveOperationView {
  id: string;
  /** `<namespace>/<source>/<operation>`: what a call names. */
  address: string;
  /** `query`, `get`, `status` or `search`. */
  kind: string;
  title: string;
  description: string;
  params: LiveParamView[];
  /** The name and type of each column it answers, in order. */
  columns: string[][];
  /** What its last probe found: `ok`, `failing` or `unknown`. */
  probe_state: string;
  probed_at: string | null;
  /** Why the last probe failed; "" when it passed or none ran. */
  probe_reason: string;
  /** Whose credential a call is sent with: the operation's own mode, else the source's; a
   *  server a release behind leaves it out. */
  credential_mode?: string;
  example: { op: string; arguments: Record<string, unknown> };
}

/** What a live source's card adds: the operations its reader may call and the addresses
 *  of its tables' schema cards. */
export interface LiveCardView {
  source_name: string;
  engine: string;
  /** The approved spec's digest. */
  active_spec: string;
  operations: LiveOperationView[];
  schema_cards: string[];
  ad_hoc_sql: boolean;
}

/** What an approved composite read's card adds: its parameters, its parts in order and a
 *  call `live.query` takes as one of its `calls`. */
export interface CompositeCardView {
  /** The approved version's digest. */
  digest: string;
  /** The JSON Schema of a call's `params`. */
  params: Record<string, unknown>;
  example: Record<string, unknown>;
  parts: { id: string; kind: string }[];
}

/** A source's card as `knowledge.source.list`, `.inspect` and a card write answer it. The
 *  item maps are inspect's and a write's, to a namespace admin; `card_lint` a namespace
 *  admin's. */
export interface SourceCardSummary {
  description: string | null;
  tags: string[];
  item_descriptions: Record<string, string> | null;
  item_tags: Record<string, string[]> | null;
  card_lint: CardLintFinding[] | null;
  authority: string;
  tags_pending: boolean | null;
  examples: CardExample[];
  lifecycle: CardLifecycle | null;
  /** Whether the source's documents are produced from Loom reads; absent from an older
   *  server. */
  derived?: boolean;
  /** Of a table or push source, to a namespace admin alone: the id of the webhook told of
   *  its erasures, "" for none; null for anyone else, absent from an older server. */
  owner_webhook?: string | null;
}

export interface CatalogCard {
  /** `source`, `repository_set`, `registration` or `composite`. */
  type: string;
  name: string;
  namespace: string;
  kind: string;
  engine: string;
  authority: string;
  owner: string;
  /** How current its copies are: `current`, `behind`, `not_syncing`, `paused`, `unknown`; or
   *  `failed` for a live registration one of whose operations failed its scheduled probe three
   *  times in a row. */
  state: string;
  description: string | null;
  tags: string[];
  date_kind: string;
  documents: number | null;
  facet_prefixes: string[];
  mode: ModeView | null;
  quality_tier: string | null;
  capabilities: Record<string, WordView>;
  clocks: ClocksView | null;
  data_sets: DataSetView[];
  items: CatalogItem[];
  pending_notice: PendingItem[];
  tags_pending: boolean | null;
  lifecycle: CardLifecycle | null;
  card_lint: CardLintFinding[] | null;
  examples: CardExample[];
  probe: ProbeView | null;
  missing_fields: string[];
  /** A namespace admin's alone, as are `cost_30d` and `card_lint`: the tab shows what the
   *  server sent and computes none of them. */
  rate: KnowledgeSourceRate | null;
  cost_30d: CostView | null;
  /** Null when no move applies; absent from an older server's card. */
  mode_advice?: ModeAdvice | null;
  /** The contract `mode`, `capabilities` and `data_sets` are read from; null unless
   *  `fields` names `contract`, on a repository set's card, and when the source's card
   *  could not be read. */
  contract: ContractView | null;
  /** A live source's operations and schema cards; null on every other card. */
  live: LiveCardView | null;
  /** An approved composite read's parameters, parts and call; null on every other card,
   *  absent from an older server's card. */
  composite?: CompositeCardView | null;
  /** How far the source's current listing has come, as the reader may see it; null unless
   *  `fields` names `progress`, absent from an older server's card. */
  progress?: KnowledgeSourceProgress | null;
  /** The header of a card an earlier page served, carrying this page's items of it. */
  continued?: boolean;
  /** Set, for a source whose copies live in the namespace, where the server withheld the
   *  copies the card and its items counted, and the spend booked for them, from a caller
   *  whose labels may hide a document of the namespace, or could not be read:
   *  `documents`, `cost_30d`, each item's `documents`, `oldest_at` and `newest_at` read
   *  null, `progress` names no figure, and `mode_advice` holds no `signals` and no
   *  `demote_live` move. Set only when the request fills a part that reads such a figure
   *  (`items` or `mode_advice`, both filled by default, `progress`, or `cost_30d` to a
   *  namespace admin); absent otherwise. */
  counts_withheld?: boolean;
}

export interface PushedSet {
  namespace: string;
  tag: string;
  documents: number;
  newest_at: string | null;
}

/** One page of `knowledge.catalog`. */
export interface KnowledgeCatalogOutput {
  sources: CatalogCard[];
  repository_sets: CatalogCard[];
  pushed_sets: PushedSet[];
  /** One line a source whose items are not listed one by one: `<namespace>/<name>: …`. */
  summary: string[];
  next: { arguments: Record<string, unknown> } | null;
  /** What the read covered: its `catalog` leg names the first reason a part was left
   *  unread, such as the cards (`cards_unread`). */
  coverage?: { legs?: CoverageLeg[] } | null;
  ignored_args?: string[] | null;
}

/** Every page `body` reads, in the server's order, following `next.cursor` up to
 *  CATALOG_MAX_PAGES; `cut` when the last page read still had a `next`. */
async function pages(
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<{ pages: KnowledgeCatalogOutput[]; cut: boolean }> {
  const read: KnowledgeCatalogOutput[] = [];
  let cursor: unknown = null;
  do {
    const page = await post<KnowledgeCatalogOutput>(
      "/v1/knowledge.catalog",
      cursor ? { ...body, cursor } : body,
      signal,
    );
    read.push(page);
    cursor = page.next?.arguments.cursor;
  } while (typeof cursor === "string" && cursor && read.length < CATALOG_MAX_PAGES);
  return { pages: read, cut: typeof cursor === "string" && !!cursor };
}

/** The namespace's whole catalogue, each card with every part the Catalogue shows, its
 *  contract included, whose link pattern the Catalogue shows beside the words. `lint` asks
 *  for the findings, which the server answers a namespace admin alone. */
export function readCatalog(
  scope: Scope,
  opts: { lint: boolean; signal?: AbortSignal },
): Promise<{ pages: KnowledgeCatalogOutput[]; cut: boolean }> {
  return pages({ org: scope.org, namespace: scope.namespace, fields: CARD_FIELDS, lint: opts.lint }, opts.signal);
}

/** One source's items as its card serves them, in server order, for the Edit card dialog.
 *  A read that names one source lists every confirmed channel a follow-mode source follows;
 *  a channel still waiting for its notice is no item. */
export async function readSourceItems(
  scope: Scope,
  name: string,
  opts: { signal?: AbortSignal } = {},
): Promise<{ items: CatalogItem[]; cut: boolean }> {
  const read = await pages(
    { org: scope.org, namespace: scope.namespace, sources: [name], fields: ["items"], include_items: true },
    opts.signal,
  );
  return {
    items: read.pages.flatMap((p) => p.sources.filter((c) => c.name === name).flatMap((c) => c.items)),
    cut: read.cut,
  };
}

/** The card of a repository's document set (`repo:<id>`) in the namespace its documents
 *  go to, for the repository's documents form; null while the catalogue lists no such set,
 *  which it does once the set's documents are counted. Throws CardUnreadError when the read
 *  left the sets or their cards unread: the server then sends a blank card or none. */
export async function readRepositorySetCard(
  scope: Scope,
  tag: string,
  opts: { signal?: AbortSignal } = {},
): Promise<CatalogCard | null> {
  const read = await pages(
    { org: scope.org, namespace: scope.namespace, kinds: ["repository"], fields: ["items"], include_items: false },
    opts.signal,
  );
  if (read.pages.some((p) => p.coverage?.legs?.some((leg) => SET_CARD_UNREAD.has(leg.reason ?? ""))))
    throw new CardUnreadError();
  return read.pages.flatMap((p) => p.repository_sets).find((c) => c.name === tag) ?? null;
}

/** One source's card holding only `fields`: its Overview's clocks and mode (which carries
 *  its tier), its Contract's mode advice. Null when the server sends no card of it. */
export async function readSourceCard(
  scope: Scope,
  name: string,
  fields: readonly string[],
  opts: { signal?: AbortSignal } = {},
): Promise<CatalogCard | null> {
  const page = await post<KnowledgeCatalogOutput>(
    "/v1/knowledge.catalog",
    { org: scope.org, namespace: scope.namespace, sources: [name], fields, include_items: false },
    opts.signal,
  );
  return page.sources.find((c) => c.name === name && !c.continued) ?? null;
}
