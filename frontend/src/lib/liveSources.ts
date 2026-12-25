// The words and checks of the Live tab under Library → Sources: a live source's state,
// breaker, operations and pending spec, the client checks of the add form and the body an
// Edit sends. Pure: no request, no view. A check item's sentence and a remove's summary are
// the server's and are shown as they are; a leg's outcome is worded by Health → Sources'
// `outcomeSummary`, the one wording of coverage, so this module declares no outcome words.
import type {
  CatalogueColumns,
  CredentialMode,
  LiveCatalogueChange,
  LiveCatalogueState,
  LiveCheckItem,
  LiveLimits,
  LiveMatcher,
  LiveOpChange,
  LiveOperationRow,
  LiveParam,
  LiveSourceAddBody,
  LiveSourceRow,
  LiveSpecDiff,
  PromqlOptions,
} from "../api/live";
import { INHERIT, sentTier, tierLine, tierValue } from "./environmentTiers";
import { ApiError, isLostConnection } from "./errors";
import { breakerCell } from "./sourceHealthWords";
import { listTimeTitle } from "./format";

/** The line a long call shows while it runs: the checklist or the golden check, on the
 *  server, within the op's own bound. */
export const CHECKING = "Checking the live source, up to 60 s";
/** What a call that timed out or lost its connection may have done. */
export const MAY_HAVE_FINISHED = "The check may have finished on the server; the list shows its result.";
export const NOT_SERVED = "This server does not serve live sources yet.";
export const EMPTY = "No live sources in this namespace.";
export const LOADING = "Loading live sources…";
export const HOSTS_LINE = "Approving lets this live source reach these hosts.";
/** What a refused add or rotate left as it was. */
export const NOTHING_REGISTERED = "Nothing was registered.";
export const OLD_CREDENTIAL_KEPT = "The old credential is still in use.";
export const ALREADY_ACTIVE = "This spec is already active.";
export const NO_OPERATION_CHANGES = "No operation changes";
export const REMOVED = "Removed.";
export const ROTATE_LOGIN_LINE = "Changing the login makes the spec need approval again.";
export const KEEP_CREDENTIAL = "Leave blank to keep the stored credential";
export const ATTEST_LABEL = "No row policy restricts this table";
export const ATTEST_LINE = "Row counts and sampled values from it may be shown to every reader of this namespace.";
export const ATTEST_ONLY_LABEL = "Physical table under a view (attest only)";
export const VALUE_COLUMNS_LINE =
  "Every reader of this namespace reads these values on the card: choose columns of categories, never one of people's names, identifiers or contact details.";
/** Why the Ad hoc SQL switch cannot be turned, by the row's `ad_hoc_sql_off`. */
export const AD_HOC_OFF: Readonly<Record<"deployment" | "role", string>> = {
  deployment: "Off for this deployment",
  role: "Needs an org admin",
};

/** The first 12 hex characters a digest is shown by; the whole digest goes in a title. */
export const shortDigest = (digest: string) => digest.slice(0, 12);
const short = shortDigest;

/** A call that ended without an answer: cancelled, timed out or cut off. The server may
 *  have finished it, so the caller reads the list again before saying anything. */
export function unanswered(e: unknown): boolean {
  if (e instanceof ApiError) return false;
  const name = typeof e === "object" && e !== null && "name" in e ? String(e.name) : "";
  if (name === "AbortError" || name === "TimeoutError") return true;
  return e instanceof Error && isLostConnection(e.message);
}

/** The refusal's reason (`detail.reason`), or "". */
export function refusalReason(e: unknown): string {
  return e instanceof ApiError && typeof e.detail.reason === "string" ? e.detail.reason : "";
}

/** The check items a refusal carries (`detail.checks`), or null. */
export function refusalChecks(e: unknown): LiveCheckItem[] | null {
  return e instanceof ApiError && Array.isArray(e.detail.checks) ? (e.detail.checks as LiveCheckItem[]) : null;
}

/** One finding of a refused spec, by its field path: the server's sentence for a spec
 *  rule, else the lint rule and the words it matched. */
export function findingLine(f: { field?: unknown; sentence?: unknown; rule?: unknown; detail?: unknown }): string {
  const field = typeof f.field === "string" ? f.field : "";
  const said =
    typeof f.sentence === "string" && f.sentence
      ? f.sentence
      : `${String(f.rule ?? "")}${typeof f.detail === "string" && f.detail ? ` ("${f.detail}")` : ""}`;
  return field ? `${field}: ${said}` : said;
}

/** The findings a refused spec carries (`detail.findings`), as lines. */
export function refusalFindings(e: unknown): string[] {
  if (!(e instanceof ApiError) || !Array.isArray(e.detail.findings)) return [];
  return e.detail.findings.filter((f): f is Record<string, unknown> => !!f && typeof f === "object").map(findingLine);
}

/** An operation's last golden-parameter probe: "ok", failing since a time with its reason's
 *  label (the stored code as its title), or not probed yet. */
export function probeState(op: Pick<LiveOperationRow, "probe_state" | "probed_at" | "probe_reason">): {
  text: string;
  since: string | null;
  code: string;
} {
  if (op.probe_state === "ok") return { text: "ok", since: null, code: "" };
  if (op.probe_state === "failing")
    return { text: probeLabel(op.probe_reason), since: op.probed_at, code: op.probe_reason };
  return { text: "not probed yet", since: null, code: "" };
}

/** The sentence of a source whose pending spec is the approved one again: a re-add or a
 *  rotate moved it to another target, and approving runs its golden check there. */
export function reapproveLine(digest: string): string {
  return `The connection changed; approve spec ${short(digest)} again to run its check on the new target`;
}

/** Whether the pending spec is the approved one, which a move to another target left
 *  waiting again. */
export function reapproving(row: Pick<LiveSourceRow, "pending_spec" | "active_spec">): boolean {
  return row.pending_spec !== "" && row.pending_spec === row.active_spec;
}

/** Whether the source serves live calls now, from its tier check and `serving`, the rules
 *  the broker applies to every call. A namespace admin reads how to fix it; anyone else,
 *  who sees no checks, reads who can. */
export function stateLine(row: LiveSourceRow, admin: boolean): string {
  // A source held for its tier serves nothing whatever its checks say.
  const tier = row.tier_check;
  if (tier?.state === "mismatch")
    return admin
      ? tierLine(tier, "registration")
      : `Not serving: tier ${tier.tier} does not match this ${tier.deployment_tier} deployment; a namespace admin sets its tier`;
  switch (row.serving) {
    case "ready":
      return "Ready";
    case "pending":
      return admin && reapproving(row) ? reapproveLine(row.pending_spec) : "Waiting for an approved spec";
    case "refused": {
      if (!admin) return "Not serving: its checks failed; a namespace admin sees why";
      const n = (row.checks ?? []).filter((c) => !c.ok).length;
      return `Refused: ${n} ${n === 1 ? "check fails" : "checks fail"}`;
    }
    case "stale": {
      const at = listTimeTitle(row.check_expires_at) || "—";
      return admin ? `Check expired at ${at}; run Check` : `Check expired at ${at}; a namespace admin runs Check`;
    }
    default:
      return row.serving;
  }
}

/** A source's breaker as Health → Sources words it, with the time an open one opened; null
 *  where the row holds none (a reader below namespace admin, or a server a release behind). */
export function breakerLine(
  row: Pick<LiveSourceRow, "breaker" | "opened_at" | "outcomes_24h">,
): { words: string; since: string | null } | null {
  if (!row.breaker) return null;
  return breakerCell({ breaker: row.breaker, opened_at: row.opened_at ?? null, outcomes_24h: row.outcomes_24h ?? {} });
}

/** The stored outcome keys with their counts, for the Outcomes cell's title. */
export function outcomeTitle(outcomes: Readonly<Record<string, number>>): string {
  return Object.entries(outcomes)
    .map(([key, n]) => `${key}: ${n}`)
    .join(", ");
}

/** Why an operation's last golden-parameter probe failed, by its stored code: the code's
 *  own words, else its class's (`upstream_error`), else the code itself. */
export const PROBE_REASON_LABELS: Readonly<Record<string, string>> = {
  "upstream_error:columns_mismatch": "Columns differ from the spec",
  "upstream_error:unknown_identifier": "A table or column is missing",
  "upstream_error:access_denied": "Access denied",
  "upstream_error:timeout": "Timed out",
  "upstream_error:limit": "Hit a limit of the source",
  upstream_error: "Upstream error",
  deadline: "Timed out",
  param_invalid: "Golden parameters no longer valid",
  estimate_over_budget: "Estimate over the row ceiling",
};

export function probeLabel(code: string): string {
  const own = (key: string) => (Object.hasOwn(PROBE_REASON_LABELS, key) ? PROBE_REASON_LABELS[key] : undefined);
  return own(code) ?? own(code.split(":", 1)[0]) ?? code;
}

/** A parameter as the operations table shows it: "service: string, required, at most 128 chars". */
export function paramText(p: LiveParam): string {
  const parts = [`${p.name}: ${p.type}`];
  if (p.required) parts.push("required");
  if (p.min != null && p.max != null) parts.push(`${p.min} to ${p.max}`);
  else if (p.min != null) parts.push(`at least ${p.min}`);
  else if (p.max != null) parts.push(`at most ${p.max}`);
  if (p.max_length != null) parts.push(`at most ${p.max_length} chars`);
  if (p.values?.length) parts.push(`one of ${p.values.join(", ")}`);
  if (p.max_range_s != null) parts.push(`range at most ${p.max_range_s} s`);
  return parts.join(", ");
}

/** Who an operation's audience admits, in the words `loom live source` prints. */
export const EVERY_READER = "Every reader of this namespace";
export const AUDIENCE_LABELS: Readonly<Record<string, string>> = {
  "role:writer": "Writers and admins",
  "role:admin": "Admins",
};

export function audienceLabel(audience: readonly string[]): string {
  if (!audience.length) return EVERY_READER;
  return audience
    .map((e) =>
      Object.hasOwn(AUDIENCE_LABELS, e)
        ? AUDIENCE_LABELS[e]
        : e.startsWith("subject:")
          ? `Subject ${e.slice("subject:".length)}`
          : e,
    )
    .join("; ");
}

/** One field of an operation a spec changes: its value before and after, worded; null
 *  where the operation had or has none. `statement` marks SQL or a view, drawn as code. */
export interface DiffField {
  field: string;
  before: string | null;
  after: string | null;
  statement: boolean;
}

export interface DiffBlock {
  id: string;
  change: LiveOpChange["change"];
  /** Set only on a changed operation the server found admits someone new. */
  widens: boolean;
  fields: DiffField[];
}

// The fields a reader of a spec change reads first: who may run it and with whose
// credential, then what it runs.
const FIRST_FIELDS = [
  "audience",
  "credential_mode",
  "sql",
  "view",
  "promql",
  "query",
  "endpoint",
  "live_op",
  "params",
  "columns",
];
const STATEMENTS = new Set(["sql", "view", "promql"]);
// A value worded as compact JSON is cut here, as `loom live source` cuts it.
const VALUE_CHARS = 200;

function worded(field: string, value: unknown): string | null {
  if (value === undefined || value === null) return null;
  if (field === "audience" && Array.isArray(value)) return audienceLabel(value.map(String));
  if (STATEMENTS.has(field) && typeof value === "string") return value;
  const json = JSON.stringify(value);
  return json.length > VALUE_CHARS ? `${json.slice(0, VALUE_CHARS - 1)}…` : json;
}

/** The operation blocks of a spec's diff: each operation's changed fields, the audience
 *  and the statement first, then the parameters, the columns and the rest. An added
 *  operation shows every field it holds, its audience among them, even an empty one. */
export function diffRows(diff: Pick<LiveSpecDiff, "changes">): DiffBlock[] {
  return diff.changes.map((c) => {
    const names = c.fields.filter((f) => f !== "id");
    const ordered = [
      ...FIRST_FIELDS.filter((f) => names.includes(f)),
      ...names.filter((f) => !FIRST_FIELDS.includes(f)),
    ];
    return {
      id: c.id,
      change: c.change,
      widens: c.change === "changed" && c.widens_audience,
      fields: ordered.map((field) => ({
        field,
        before: worded(field, c.before?.[field]),
        after: worded(field, c.after?.[field]),
        statement: STATEMENTS.has(field),
      })),
    };
  });
}

// ---- entity catalogues

const CATALOGUE_CHIPS: Readonly<Record<string, string>> = {
  awaiting_approval: "Awaiting approval",
  first_run: "First run pending",
  fresh: "Fresh",
  stale: "Stale",
  removed: "Removed",
};

/** A catalogue's state as its chip reads it; a state a later server adds, as it is. */
export function catalogueChip(state: string): string {
  return CATALOGUE_CHIPS[state] ?? state;
}

// What a run left out, by the server's reason: counts only, never a value.
const CATALOGUE_DROPS: Readonly<Record<string, string>> = {
  duplicate_key: "repeated keys",
  key_invalid: "invalid keys",
  contact_in_clear: "contacts in a key, attribute or partition",
  limit: "rows past a record bound",
  match_key_undeclared: "undeclared match keys",
  attribute_undeclared: "undeclared attributes",
  alias_invalid: "invalid aliases",
  address_invalid: "match values no address holds",
  contact: "contacts in names, aliases or match values",
  spec_mismatch: "records the kind's spec refuses",
  person_excluded: "erased people",
  foreign_origin: "keys another source owns",
};

/** What a catalogue's last run left out, each reason in words with its count; a reason a
 *  later server adds, as it is. '' when it left nothing out. */
export function catalogueDropWords(dropped: Readonly<Record<string, number>> | undefined): string {
  return Object.entries(dropped ?? {})
    .map(([reason, n]) => `${CATALOGUE_DROPS[reason] ?? reason} ${n.toLocaleString()}`)
    .join(", ");
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

/** What a catalogue reads, after its key: its names, its attribute columns and its
 *  partition column. */
function readsWords(columns: Partial<CatalogueColumns>, partition: unknown): string {
  const names = (columns.names ?? []).map(String);
  const attributes = Object.entries(asRecord(columns.attributes)).map(([a, c]) => `${a}=${String(c)}`);
  return [
    `key ${String(columns.key ?? "")}`,
    names.length ? `names ${names.join(", ")}` : "no names",
    attributes.length ? `attributes ${attributes.join(", ")}` : "no attributes",
    typeof partition === "string" && partition ? `partition column ${partition}` : "one partition",
  ].join(" · ");
}

/** A namespace admin's line of what a catalogue reads; null where the row carries no
 *  declaration. */
export function catalogueDetailLine(c: Pick<LiveCatalogueState, "columns" | "partition_column">): string | null {
  if (!c.columns) return null;
  const words = readsWords(c.columns, c.partition_column);
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function catalogueValue(value: unknown): string {
  if (value === undefined || value === null) return "-";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length > VALUE_CHARS ? `${text.slice(0, VALUE_CHARS - 1)}…` : text;
}

/** One catalogue a spec's approval adds, changes or removes: its line, and for a changed
 *  one each field before and after. */
export interface CatalogueChangeBlock {
  operation: string;
  line: string;
  fields: string[];
}

/** The catalogue changes of a spec's diff, in the words `loom live source` prints. */
export function catalogueChangeLines(changes: readonly LiveCatalogueChange[] | undefined): CatalogueChangeBlock[] {
  return (changes ?? []).map((c) => {
    const before = asRecord(c.before);
    const after = asRecord(c.after);
    if (c.change === "added") {
      const reads = readsWords(asRecord(after.columns), after.partition_column);
      return {
        operation: c.operation,
        line: `New catalogue: ${c.operation} -> ${String(after.entity_kind ?? "")} · ${reads}`,
        fields: [],
      };
    }
    if (c.change === "removed") {
      return {
        operation: c.operation,
        line: `Removed catalogue: ${c.operation} -> ${String(before.entity_kind ?? "")}`,
        fields: [],
      };
    }
    return {
      operation: c.operation,
      line: `Changed catalogue: ${c.operation}`,
      fields: c.fields.map((f) => `${f}: ${catalogueValue(before[f])} -> ${catalogueValue(after[f])}`),
    };
  });
}

// ---- the add form

/** Copies of the server's patterns: a table `db.table`, a value column `db.table.column`
 *  and a column. The server checks the same and stays the authority. */
export const OBJECT_RE = /^[A-Za-z_][A-Za-z0-9_]{0,127}\.[A-Za-z_][A-Za-z0-9_]{0,127}$/;
export const VALUE_COLUMN_RE =
  /^[A-Za-z_][A-Za-z0-9_]{0,127}\.[A-Za-z_][A-Za-z0-9_]{0,127}\.[A-Za-z_][A-Za-z0-9_]{0,127}$/;
export const COLUMN_RE = /^[A-Za-z_][A-Za-z0-9_]{0,127}$/;

export type LineKind = "object" | "value_column" | "filter";

/** What is wrong with one line of the form, or null: its shape, and for a value column or
 *  a required filter, whether its table is one of the source's tables. `engine` names a
 *  table's shape in the line. */
export function lineProblem(
  kind: LineKind,
  line: string,
  objects: readonly string[],
  engine = "clickhouse",
): string | null {
  const text = line.trim();
  if (kind === "object") return OBJECT_RE.test(text) ? null : `Use ${tableShape(engine)}`;
  let table: string;
  if (kind === "value_column") {
    if (!VALUE_COLUMN_RE.test(text)) return "Use db.table.column";
    table = text.slice(0, text.lastIndexOf("."));
  } else {
    const [t = "", column = "", ...more] = text.split(":").map((p) => p.trim());
    if (more.length || !OBJECT_RE.test(t) || !COLUMN_RE.test(column)) return "Use db.table: column";
    table = t;
  }
  return objects.includes(table) ? null : `${table} is not one of this source's tables`;
}

/** The non-empty lines of a text area. */
export function lines(text: string): string[] {
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
}

/** The placeholders of Port and Database: what the server stores for an empty field. */
export const ENGINE_DEFAULTS: Readonly<Record<string, { port?: number; database?: string }>> = {
  clickhouse: { port: 8443, database: "default" },
  postgres: { port: 5432 },
  promql: { port: 443 },
};

/** The engines a person registers in the dialog, by their labels. */
export const ADDED_ENGINES: readonly { engine: "clickhouse" | "postgres" | "promql" | "mapped"; label: string }[] = [
  { engine: "clickhouse", label: "ClickHouse" },
  { engine: "postgres", label: "Postgres" },
  { engine: "promql", label: "PromQL (Prometheus-compatible API)" },
  { engine: "mapped", label: "Mapped operations (source worker)" },
];

/** The fields of a mapped source, by their labels: the source worker holds every upstream
 *  credential, so the source names no host and takes no credential. */
export const MAPPED_LABELS = {
  workerId: "Source worker id",
  profileDigest: "Live profile digest",
  accountProfileDigest: "Account profile digest (optional)",
  placementValues: "Placement values (one per line)",
} as const;
export const MAPPED_LINE =
  "The source worker runs the live profile's operations and holds every upstream credential; Loom stores none.";
/** Copies of the server's patterns: a worker id is a UUID, a profile digest 64 hex. */
export const WORKER_ID_RE = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
export const DIGEST_RE = /^[0-9a-f]{64}$/;
/** The most placement values a mapped source holds, and the longest one. */
export const PLACEMENT_VALUES_MAX = 256;
export const PLACEMENT_VALUE_CHARS = 256;

/** How a table of the engine is written: its database or schema, then its name. */
export function tableShape(engine: string): string {
  return engine === "postgres" ? "schema.table" : "db.table";
}

/** Whether the engine takes ClickHouse's own fields: attested tables, replica hosts,
 *  required filters and value columns. The server refuses them for any other. */
export function takesClickHouseFields(engine: string): boolean {
  return engine === "clickhouse";
}

/** How a PromQL source signs in; the server derives its credential mode from this. */
export const AUTH_LABELS: Readonly<Record<PromqlOptions["auth"], string>> = {
  bearer: "Bearer token",
  basic: "Login and password",
  none: "No credential",
};

export const MATCHER_OPS: readonly LiveMatcher["op"][] = ["=", "!=", "=~", "!~"];
/** A copy of the server's label name pattern; `__name__` is refused there too. */
export const LABEL_RE = /^[a-zA-Z_][a-zA-Z0-9_]{0,127}$/;
export const MATCHERS_LINE =
  "Loom adds each matcher to every selector of every query and withholds a returned series that contradicts one. The credential or a tenant header is the boundary; the matchers are a second guard.";
/** The caps a PromQL query is checked against before it is sent. */
export const PROMQL_CAPS = ["max_range_s", "min_step_s", "max_points_per_series", "max_series"] as const;
// The limits that bound a source that estimates no rows: a PromQL source besides its caps,
// and a mapped one.
const ROWLESS_LIMITS: readonly (keyof LiveLimits)[] = ["max_execution_s", "max_in_flight", "permission_lag_s"];

/** The limit fields the Advanced section shows for an engine. */
export function advancedLimits(engine: string): readonly (keyof LiveLimits)[] {
  return engine === "promql" || engine === "mapped" ? ROWLESS_LIMITS : LIMIT_FIELDS;
}

export function emptyPromql(): PromqlOptions {
  return {
    path_prefix: "",
    auth: "bearer",
    tenant_header: "",
    tenant_value: "",
    enforced_matchers: [],
  };
}

/** What is wrong with one matcher line, or null; the server checks a regular expression. */
export function matcherProblem(m: LiveMatcher): string | null {
  const label = m.label.trim();
  if (!LABEL_RE.test(label)) return "Use a label name";
  return label === "__name__" ? "A matcher cannot name __name__" : null;
}

/** The credential modes a person chooses per engine. A control is shown only where there is
 *  more than one; the server refuses any other. */
export const ENGINE_MODES: Readonly<Record<string, readonly CredentialMode[]>> = {
  clickhouse: ["service"],
  postgres: ["service"],
  promql: [],
  mapped: ["service", "connected", "obo", "none"],
};

export function choosesMode(engine: string): boolean {
  return (ENGINE_MODES[engine] ?? []).length > 1;
}

/** Whose credential a call of each mode reads with, as an operation card words it. */
export const MODE_LINES: Readonly<Record<CredentialMode, string>> = {
  service: "The source's service credential",
  connected: "Each person's own account",
  obo: "Each person's own account, also for an agent acting for them",
  none: "No credential",
};
export const ATTESTED_LINE = "POST attested as a read";

/** Whose credential an operation's calls read with, and whether its POST was attested to
 *  only read; a server a release behind sends neither, and its operations read as the
 *  service. */
export function modeLine(op: Pick<LiveOperationRow, "credential_mode" | "attested">): string {
  const line = MODE_LINES[op.credential_mode ?? "service"];
  return op.attested ? `${line}; ${ATTESTED_LINE}` : line;
}

/** The label of the box that attests one operation's POST only reads, and what the boxes
 *  are for. */
export const attestPostLabel = (op: string) => `${op} sends POST and only reads`;
export const ATTEST_POSTS_LEGEND = "Operations that send POST";
export const ATTEST_POSTS_LINE = "The spec is set only when you attest that each of these operations only reads.";

/** The operations of a mapped spec's JSON whose call is a POST, which approving needs the
 *  admin to attest only read; none for text that is not such a spec. */
export function postOperations(text: string): string[] {
  let spec: unknown;
  try {
    spec = JSON.parse(text);
  } catch {
    return [];
  }
  const ops = spec && typeof spec === "object" ? (spec as { live_ops?: unknown }).live_ops : undefined;
  if (!Array.isArray(ops)) return [];
  return ops.flatMap((op) => {
    const o = (op ?? {}) as { name?: unknown; call?: { method?: unknown } | null };
    return typeof o.name === "string" && o.call?.method === "POST" ? [o.name] : [];
  });
}

/** Whether a source seals a credential, so Rotate is offered. */
export function sealsCredential(row: Pick<LiveSourceRow, "engine" | "credential_mode">): boolean {
  return row.credential_mode !== "none" && row.engine !== "mapped";
}

export const LIMIT_FIELDS = [
  "estimate_max_rows",
  "max_execution_s",
  "max_range_s",
  "min_step_s",
  "max_points_per_series",
  "max_series",
  "max_in_flight",
  "permission_lag_s",
] as const satisfies readonly (keyof LiveLimits)[];

/** Each limit's field label. */
export const LIMIT_LABELS: Readonly<Record<keyof LiveLimits, string>> = {
  estimate_max_rows: "Most rows an operation may read",
  max_execution_s: "Longest statement (s)",
  max_range_s: "Widest time range (s)",
  min_step_s: "Finest step (s)",
  max_points_per_series: "Most points per series",
  max_series: "Most series per call",
  max_in_flight: "Legs at once per process",
  permission_lag_s: "Permission lag (s)",
};

/** Each limit's default, the server's, shown as its field's placeholder. */
export const LIMIT_DEFAULTS: LiveLimits = {
  estimate_max_rows: 1_000_000_000,
  max_execution_s: 60,
  max_range_s: 604_800,
  min_step_s: 15,
  max_points_per_series: 11_000,
  max_series: 500,
  max_in_flight: 4,
  permission_lag_s: 60,
};

/** One table row of the form: a table the source reads, or a physical table under a view
 *  that is only attested. */
export interface ObjectLine {
  table: string;
  attested: boolean;
  attestOnly: boolean;
}

/** The add form as typed. Numbers stay text until sent: an empty Port or Database, or an
 *  empty limit, takes the server's default. */
export interface LiveSourceForm {
  name: string;
  engine: string;
  credentialMode: string;
  host: string;
  port: string;
  secure: boolean;
  database: string;
  login: string;
  credential: string;
  objects: ObjectLine[];
  limits: Record<keyof LiveLimits, string>;
  replicaHosts: string;
  requiredFilters: string;
  valueColumns: string;
  adHocSql: boolean;
  promql: PromqlOptions;
  // A mapped source's own fields.
  workerId: string;
  profileDigest: string;
  accountProfileDigest: string;
  placementValues: string;
  /** `INHERIT` or a tier of its own. */
  tier: string;
  /** The override reason, sent only while the tier field asks for one. */
  tierReason: string;
}

export function emptyForm(engine = "clickhouse"): LiveSourceForm {
  return {
    name: "",
    engine,
    credentialMode: ENGINE_MODES[engine]?.[0] ?? "service",
    host: "",
    port: "",
    secure: true,
    database: "",
    login: "",
    credential: "",
    objects: [{ table: "", attested: false, attestOnly: false }],
    limits: Object.fromEntries(LIMIT_FIELDS.map((f) => [f, ""])) as Record<keyof LiveLimits, string>,
    replicaHosts: "",
    requiredFilters: "",
    valueColumns: "",
    adHocSql: false,
    promql: emptyPromql(),
    workerId: "",
    profileDigest: "",
    accountProfileDigest: "",
    placementValues: "",
    tier: INHERIT,
    tierReason: "",
  };
}

/** The add form for another engine: what both engines take kept, the port and the
 *  credential mode back to the engine's, and the fields the engine refuses emptied. */
export function withEngine(form: LiveSourceForm, engine: string): LiveSourceForm {
  const empty = emptyForm(engine);
  if (takesClickHouseFields(engine)) return { ...form, engine, port: "", credentialMode: empty.credentialMode };
  return {
    ...form,
    engine,
    port: "",
    credentialMode: empty.credentialMode,
    objects: form.objects.filter((o) => !o.attestOnly).map((o) => ({ ...o, attested: false })),
    replicaHosts: "",
    requiredFilters: "",
    valueColumns: "",
  };
}

/** The form of an Edit: every field the row shows, the credential blank, which keeps the
 *  stored one. */
export function formOf(row: LiveSourceRow): LiveSourceForm {
  const attested = row.attested_objects ?? [];
  const limits = row.limits ?? LIMIT_DEFAULTS;
  return {
    name: row.name,
    engine: row.engine,
    credentialMode: row.credential_mode,
    host: row.host ?? "",
    port: row.port != null ? String(row.port) : "",
    secure: row.secure ?? true,
    database: row.database ?? "",
    login: row.login ?? "",
    credential: "",
    objects: [
      ...row.objects.map((table) => ({ table, attested: attested.includes(table), attestOnly: false })),
      ...attested.filter((t) => !row.objects.includes(t)).map((table) => ({ table, attested: true, attestOnly: true })),
    ],
    limits: Object.fromEntries(LIMIT_FIELDS.map((f) => [f, String(limits[f])])) as Record<keyof LiveLimits, string>,
    replicaHosts: (row.replica_hosts ?? []).join("\n"),
    requiredFilters: Object.entries(row.required_filters ?? {})
      .map(([t, c]) => `${t}: ${c}`)
      .join("\n"),
    valueColumns: (row.value_columns ?? []).join("\n"),
    adHocSql: row.ad_hoc_sql_stored ?? false,
    promql: row.promql
      ? { ...row.promql, enforced_matchers: row.promql.enforced_matchers.map((m) => ({ ...m })) }
      : emptyPromql(),
    workerId: row.worker_id ?? "",
    profileDigest: row.profile_digest ?? "",
    accountProfileDigest: row.account_profile_digest ?? "",
    placementValues: (row.placement_values ?? []).join("\n"),
    tier: tierValue(row.tier),
    tierReason: "",
  };
}

// The PromQL options as sent: each text trimmed, a matcher with no label left out.
function promqlOf(form: LiveSourceForm): PromqlOptions {
  const p = form.promql;
  return {
    path_prefix: p.path_prefix.trim(),
    auth: p.auth,
    tenant_header: p.tenant_header.trim(),
    tenant_value: p.tenant_value.trim(),
    enforced_matchers: p.enforced_matchers
      .filter((m) => m.label.trim())
      .map((m) => ({ label: m.label.trim(), op: m.op, value: m.value })),
  };
}

/** The fields the form sends, as the wire names them. */
export function formFields(
  form: LiveSourceForm,
): Omit<LiveSourceAddBody, "org" | "namespace"> & { limits: LiveLimits } {
  const tables = form.objects.map((o) => ({ ...o, table: o.table.trim() })).filter((o) => o.table);
  const port = form.port.trim();
  const database = form.database.trim();
  return {
    name: form.name.trim(),
    host: form.host.trim(),
    port: port ? Number(port) : null,
    secure: form.secure,
    database: database || null,
    login: form.login.trim(),
    objects: tables.filter((o) => !o.attestOnly).map((o) => o.table),
    attested_objects: tables.filter((o) => o.attested).map((o) => o.table),
    replica_hosts: lines(form.replicaHosts),
    required_filters: Object.fromEntries(
      lines(form.requiredFilters).map((l) => l.split(":").map((p) => p.trim()) as [string, string]),
    ),
    value_columns: lines(form.valueColumns),
    limits: Object.fromEntries(
      LIMIT_FIELDS.map((f) => [f, form.limits[f].trim() ? Number(form.limits[f]) : LIMIT_DEFAULTS[f]]),
    ) as unknown as LiveLimits,
    ad_hoc_sql: form.adHocSql,
    credential_mode: form.credentialMode as CredentialMode,
    promql: promqlOf(form),
    worker_id: form.workerId.trim(),
    profile_digest: form.profileDigest.trim(),
    account_profile_digest: form.accountProfileDigest.trim() || null,
    placement_values: lines(form.placementValues),
  };
}

// The fields of `formFields` an engine stores; a PromQL source reads no tables, no
// database and no replicas, a mapped one names no host and holds no credential, and the
// server refuses the rest.
const PROMQL_KEYS = new Set(["host", "port", "secure", "login", "limits", "promql"]);
const MAPPED_KEYS = new Set([
  "worker_id",
  "profile_digest",
  "account_profile_digest",
  "placement_values",
  "limits",
  "credential_mode",
]);
const OWN_KEYS: Readonly<Record<string, ReadonlySet<string>>> = { promql: PROMQL_KEYS, mapped: MAPPED_KEYS };
// Every other engine's: the database fields.
const NOT_DATABASE_KEYS = new Set([
  "promql",
  "worker_id",
  "profile_digest",
  "account_profile_digest",
  "placement_values",
]);

// Equal as the server stores them: an object's keys and a list of names in order, so two
// maps or two lists that hold the same entries are the same.
function same(a: unknown, b: unknown): boolean {
  const canonical = (v: unknown): unknown => {
    if (Array.isArray(v)) return v.every((x) => typeof x === "string") ? [...v].sort() : v;
    if (v && typeof v === "object")
      return Object.fromEntries(Object.entries(v as Record<string, unknown>).sort(([x], [y]) => x.localeCompare(y)));
    return v;
  };
  return JSON.stringify(canonical(a)) === JSON.stringify(canonical(b));
}

/** What an Edit sends besides the source's org, namespace and name: each field of the
 *  source's engine whose value differs from the row's, `limits` and a PromQL source's
 *  `promql` whole when any part of them changed, a cleared Port, Database or account
 *  profile digest as null (the server stores the engine default then), never the ad hoc
 *  SQL switch while the caller cannot turn it, and the credential only when typed. Every
 *  other field keeps its stored value on the server. */
export function changedFields(row: LiveSourceRow, form: LiveSourceForm): Partial<LiveSourceAddBody> {
  const sent = formFields(form);
  const stored: Partial<Record<keyof typeof sent, unknown>> = {
    host: row.host ?? "",
    port: row.port ?? null,
    secure: row.secure ?? true,
    database: row.database ?? null,
    login: row.login ?? "",
    objects: row.objects,
    attested_objects: row.attested_objects ?? [],
    replica_hosts: row.replica_hosts ?? [],
    required_filters: row.required_filters ?? {},
    value_columns: row.value_columns ?? [],
    limits: row.limits ?? LIMIT_DEFAULTS,
    credential_mode: row.credential_mode,
    promql: row.promql ?? emptyPromql(),
    worker_id: row.worker_id ?? "",
    profile_digest: row.profile_digest ?? "",
    account_profile_digest: row.account_profile_digest ?? null,
    placement_values: row.placement_values ?? [],
  };
  const own = OWN_KEYS[row.engine];
  const applies = (key: string) => (own ? own.has(key) : !NOT_DATABASE_KEYS.has(key));
  const out: Partial<LiveSourceAddBody> = {};
  for (const key of Object.keys(stored) as (keyof typeof stored)[]) {
    if (key === "credential_mode" && !choosesMode(row.engine)) continue;
    if (!applies(key)) continue;
    if (!same(sent[key], stored[key])) Object.assign(out, { [key]: sent[key] });
  }
  if (form.tier !== tierValue(row.tier)) out.tier = sentTier(form.tier);
  if (row.engine === "mapped") return out;
  if (!row.ad_hoc_sql_off && form.adHocSql !== (row.ad_hoc_sql_stored ?? false)) out.ad_hoc_sql = form.adHocSql;
  if (form.credential) out.credential = form.credential;
  return out;
}

/** The body of a first add: every field typed, none left empty, so each empty one takes
 *  the server's default, and an add with no credential reads the server's sentence that
 *  asks for one. */
export function addBody(form: LiveSourceForm): Omit<LiveSourceAddBody, "org" | "namespace"> {
  const f = formFields(form);
  if (form.engine === "mapped") {
    const body: Omit<LiveSourceAddBody, "org" | "namespace"> = {
      name: f.name,
      engine: "mapped",
      worker_id: f.worker_id,
      profile_digest: f.profile_digest,
    };
    if (f.account_profile_digest) body.account_profile_digest = f.account_profile_digest;
    if (f.placement_values?.length) body.placement_values = f.placement_values;
    if (!same(f.limits, LIMIT_DEFAULTS)) body.limits = f.limits;
    if (form.tier !== INHERIT) body.tier = form.tier;
    return body;
  }
  if (form.engine === "promql") {
    const p = f.promql ?? emptyPromql();
    const body: Omit<LiveSourceAddBody, "org" | "namespace"> = {
      name: f.name,
      engine: "promql",
      host: f.host,
      secure: f.secure,
      promql: p,
    };
    if (f.port != null) body.port = f.port;
    if (p.auth === "basic") body.login = f.login;
    if (p.auth !== "none" && form.credential) body.credential = form.credential;
    if (!same(f.limits, LIMIT_DEFAULTS)) body.limits = f.limits;
    if (f.ad_hoc_sql) body.ad_hoc_sql = true;
    if (form.tier !== INHERIT) body.tier = form.tier;
    return body;
  }
  const body: Omit<LiveSourceAddBody, "org" | "namespace"> = {
    name: f.name,
    engine: form.engine as LiveSourceAddBody["engine"],
    host: f.host,
    secure: f.secure,
    login: f.login,
    objects: f.objects,
  };
  if (form.credential) body.credential = form.credential;
  if (f.port != null) body.port = f.port;
  if (f.database != null) body.database = f.database;
  if (choosesMode(form.engine)) body.credential_mode = f.credential_mode;
  if (f.attested_objects?.length) body.attested_objects = f.attested_objects;
  if (f.replica_hosts?.length) body.replica_hosts = f.replica_hosts;
  if (Object.keys(f.required_filters ?? {}).length) body.required_filters = f.required_filters;
  if (f.value_columns?.length) body.value_columns = f.value_columns;
  if (!same(f.limits, LIMIT_DEFAULTS)) body.limits = f.limits;
  if (f.ad_hoc_sql) body.ad_hoc_sql = true;
  if (form.tier !== INHERIT) body.tier = form.tier;
  return body;
}

/** The override reason a save sends: the typed one, trimmed, while the tier field asks for
 *  one (`tierNeedsReason`); nothing otherwise, so a reason left from another tier is not
 *  sent. */
export function tierReasonField(form: LiveSourceForm, asked: boolean): Pick<LiveSourceAddBody, "tier_override_reason"> {
  const reason = form.tierReason.trim();
  return asked && reason ? { tier_override_reason: reason } : {};
}

/** The words a not-applied line shows for each tier field a save sends: a server a
 *  release behind stores the source without them, so it takes the deployment's tier. */
export const TIER_FIELD_LABELS: Readonly<Record<string, string>> = {
  tier: "the environment tier",
  tier_override_reason: "the tier override reason",
};
export const TIER_NOT_STORED_THEN = "Set the tier with Edit after the upgrade.";

/** The tier fields `body` sends, which its answer must not name in `ignored_args`. */
export const sentTierFields = (body: object): string[] => Object.keys(TIER_FIELD_LABELS).filter((f) => f in body);

/** What is wrong with a typed Port, or null: an empty one takes the engine's default, and
 *  any other must be a port number, which the browser would otherwise send as null. */
export function portProblem(text: string): string | null {
  const port = text.trim();
  return !port || (/^\d{1,5}$/.test(port) && Number(port) >= 1 && Number(port) <= 65_535) ? null : "Use a port number";
}

/** What is wrong with a mapped source's fields, or null each: a worker id that is no UUID,
 *  a profile digest that is not 64 lowercase hex (an account profile's only when typed),
 *  and placement values past their number or length. */
export function mappedProblems(form: LiveSourceForm): {
  workerId: string | null;
  profileDigest: string | null;
  accountProfileDigest: string | null;
  placementValues: string | null;
} {
  const digest = (text: string) => (DIGEST_RE.test(text.trim()) ? null : "Use the 64 hex characters of the digest");
  const values = lines(form.placementValues);
  return {
    workerId: WORKER_ID_RE.test(form.workerId.trim()) ? null : "Use the worker's UUID",
    profileDigest: digest(form.profileDigest),
    accountProfileDigest: form.accountProfileDigest.trim() ? digest(form.accountProfileDigest) : null,
    placementValues:
      values.length > PLACEMENT_VALUES_MAX
        ? `At most ${PLACEMENT_VALUES_MAX} values`
        : values.some((v) => v.length > PLACEMENT_VALUE_CHARS)
          ? `A value holds at most ${PLACEMENT_VALUE_CHARS} characters`
          : null,
  };
}

/** Each bad field or line of the form, by the field it belongs to: a Port that is no port
 *  number, and a table, a value column or a required filter whose shape is wrong or whose
 *  table is not one of the source's. */
export function formProblems(form: LiveSourceForm): {
  port: string | null;
  objects: (string | null)[];
  valueColumns: string | null;
  filters: string | null;
  matchers: (string | null)[];
} {
  if (form.engine === "mapped") return { port: null, objects: [], valueColumns: null, filters: null, matchers: [] };
  if (form.engine === "promql")
    return {
      port: portProblem(form.port),
      objects: [],
      valueColumns: null,
      filters: null,
      matchers: form.promql.enforced_matchers.map((m) => (m.label.trim() || m.value ? matcherProblem(m) : null)),
    };
  const tables = form.objects.map((o) => o.table.trim());
  const read = form.objects.filter((o) => !o.attestOnly && o.table.trim()).map((o) => o.table.trim());
  const first = (kind: LineKind, text: string) =>
    lines(text)
      .map((l) => lineProblem(kind, l, read))
      .find((p) => p !== null) ?? null;
  return {
    port: portProblem(form.port),
    objects: tables.map((t) => (t ? lineProblem("object", t, [], form.engine) : null)),
    valueColumns: first("value_column", form.valueColumns),
    filters: first("filter", form.requiredFilters),
    matchers: [],
  };
}
