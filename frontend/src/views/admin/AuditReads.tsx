import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Select } from "@clickhouse/click-ui/Select";
import { Table, type TableRowType } from "@clickhouse/click-ui/Table";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  auditReads,
  type AuditReadsInput,
  type AuditReadsOutput,
  type MyNamespaceEntry,
  type ReceiptRow,
  type WhoAmI,
} from "../../api";
import { Alert } from "../../components/ui/Alert";
import { fieldError } from "../../components/ui/fieldError";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { Loading } from "../../components/ui/Loading";
import { Modal } from "../../components/ui/Modal";
import * as words from "../../lib/auditWords";
import { parseChTime } from "../../lib/chTime";
import { ApiError } from "../../lib/errors";
import { isRolloutIncomplete, ROLLOUT_LINE } from "../../lib/errorWords";
import { utcDate } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { adminOn, hasOrgAdminClaim, rowRole, tokenRolesUnread } from "../../lib/role";
import { setViewParam, urlParam, useStore } from "../../lib/state";

const PAGE_SIZE = 50;
const DAY_MS = 86_400_000;
// The selects' "every namespace" and "any kind": no namespace or kind is named "*".
const EVERY = "*";

/** The filters as typed; a blank one is not sent. */
export interface ReadFilters {
  namespace: string;
  actor: string;
  person: string;
  bot: string;
  source: string;
  kind: string;
  key: string;
  request: string;
  run: string;
}

const NO_FILTERS: ReadFilters = {
  namespace: "",
  actor: "",
  person: "",
  bot: "",
  source: "",
  kind: "",
  key: "",
  request: "",
  run: "",
};

/** A query's first page: its window and the filters in force. No namespace unless one is
 *  picked, so the server answers every namespace the caller administers. An item is one kind
 *  and one key together. */
export function firstInput(org: string, f: ReadFilters, since: Date, until: Date): AuditReadsInput {
  const input: AuditReadsInput = { org, since: since.toISOString(), until: until.toISOString(), limit: PAGE_SIZE };
  const actor = f.actor.trim();
  const person = f.person.trim();
  const bot = f.bot.trim();
  const source = f.source.trim();
  const key = f.key.trim();
  const request = f.request.trim();
  const run = f.run.trim();
  if (f.namespace) input.namespace = f.namespace;
  if (actor) input.actor = [actor];
  if (person) input.person = person;
  if (bot) input.bot = bot;
  if (source) input.source_id = source;
  if (f.kind && key) input.item = { kind: f.kind, key };
  if (request) input.request_id = request;
  if (run) input.run = run;
  return input;
}

/** The namespaces the Namespace filter offers: those list_mine says the caller administers
 *  (`rowRole`) and those an admin claim reaches (`adminOn`), or every active row for an org
 *  admin claim, and while list_mine did not read the token's own roles
 *  (`tokenRolesUnread`), where the server decides. */
function administered(whoami: WhoAmI | null, mine: MyNamespaceEntry[] | null): string[] {
  if (!whoami || !mine) return [];
  const everywhere = hasOrgAdminClaim(whoami) || tokenRolesUnread(whoami, mine);
  const names = mine
    .filter(
      (row) =>
        row.status !== "pending" &&
        (everywhere || adminOn(whoami, row.namespace) || rowRole(whoami, row, mine) === "admin"),
    )
    .map((row) => row.namespace);
  return [...new Set(names)].sort();
}

type Column = keyof typeof words.RECEIPT_COLUMNS;
type OptionalColumn = Exclude<Column, "when" | "namespace" | "operation" | "item" | "request">;

// A column of these shows only when a row of the query's first page holds a value: an
// older server, which names fewer fields, leaves its columns out.
const OPTIONAL: Record<OptionalColumn, (row: ReceiptRow) => string> = {
  source: (row) => row.source_id ?? "",
  leg: (row) => row.leg ?? "",
  credential: (row) => row.credential_mode ?? "",
  bot: (row) => row.bot ?? "",
  reader: (row) => row.actor ?? "",
  person: (row) => row.person ?? "",
  audience: (row) => (row.audience ?? []).join(", "),
};

/** The columns a query shows, decided on its first page. */
export function columnsOf(rows: ReceiptRow[]): Column[] {
  const optional = (Object.keys(OPTIONAL) as OptionalColumn[]).filter((c) => rows.some((r) => OPTIONAL[c](r) !== ""));
  return ["when", "namespace", "operation", "item", ...optional, "request"];
}

/** Why a page could not be shown, as the tab words it. A refusal of a query that named a
 *  namespace is about that namespace alone. */
type Failure = "expired" | "no_admin" | "not_namespace_admin" | "rollout" | "other";

function failureOf(err: unknown, sent: AuditReadsInput): Failure {
  if (isRolloutIncomplete(err) || isOpAbsent(err)) return "rollout";
  if (err instanceof ApiError && err.status === 422 && err.detail.reason === "page_expired") return "expired";
  if (err instanceof ApiError && err.code === "AUTH_INSUFFICIENT")
    return sent.namespace ? "not_namespace_admin" : "no_admin";
  return "other";
}

interface Pages {
  /** The page shown, once read. */
  out: AuditReadsOutput | null;
  error: unknown;
  loading: boolean;
  /** Zero-based: how many continuations were followed to reach this page. */
  index: number;
  columns: Column[];
  next: () => void;
  previous: () => void;
  /** Back to the first page, read again. */
  restart: () => void;
  retry: () => void;
}

/** The pages of one query: its first page, then each continuation followed, kept as a stack
 *  so Previous re-reads the page before. A new `first` starts a new query. */
function useReceiptPages(first: AuditReadsInput): Pages {
  const [stack, setStack] = useState<AuditReadsInput[]>([]);
  const [answer, setAnswer] = useState<{ input: AuditReadsInput; out: AuditReadsOutput } | null>(null);
  const [failed, setFailed] = useState<{ input: AuditReadsInput; error: unknown } | null>(null);
  const [columns, setColumns] = useState<Column[] | null>(null);
  const [tries, setTries] = useState(0);
  const [readFor, setReadFor] = useState(first);
  if (readFor !== first) {
    setReadFor(first);
    setStack([]);
    setAnswer(null);
    setFailed(null);
    setColumns(null);
  }
  const input = stack.at(-1) ?? first;
  const atFirst = stack.length === 0;
  useAbortableEffect(
    (signal, live) =>
      auditReads(input, { signal }).then(
        (out) => {
          if (!live()) return;
          setAnswer({ input, out });
          // Decided once per query: a later page, or a return to the first, keeps it.
          if (atFirst) setColumns((c) => c ?? columnsOf(out.rows ?? []));
        },
        (error: unknown) => {
          if (live()) setFailed({ input, error });
        },
      ),
    [input, tries],
  );
  const out = answer?.input === input ? answer.out : null;
  const error = failed?.input === input ? failed.error : null;
  return {
    out,
    error,
    loading: !out && !error,
    index: stack.length,
    columns: columns ?? columnsOf(out?.rows ?? []),
    next: () => {
      const call = out?.next;
      if (call) setStack((s) => [...s, call.arguments]);
    },
    previous: () => setStack((s) => s.slice(0, -1)),
    restart: () => {
      setStack([]);
      setFailed(null);
      setTries((n) => n + 1);
    },
    retry: () => {
      setFailed(null);
      setTries((n) => n + 1);
    },
  };
}

/** The Audit log's Reads tab: the read receipts of the namespaces the caller administers,
 *  newest first, 50 a page. `period` is the page's time window in days. */
export function AuditReads({
  org,
  period,
  onPeriod,
}: {
  org: string;
  period: words.AuditPeriodDays;
  onPeriod: (value: string) => void;
}) {
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const namespaces = useMemo(() => administered(whoami, mine), [whoami, mine]);
  // `?run_id=` opens the tab filtered by that run, as a labelled output's "Reads of this
  // run" link asks; the address then names the run filter in force.
  const [seeded] = useState<ReadFilters>(() => ({ ...NO_FILTERS, run: urlParam("run_id") ?? "" }));
  const [draft, setDraft] = useState(seeded);
  const [applied, setApplied] = useState(seeded);
  // The request whose receipts the drawer lists, "" while it is closed.
  const [request, setRequest] = useState("");
  // The window is taken when the query starts, so every page of it reads the same one.
  const first = useMemo(() => {
    const until = new Date();
    return firstInput(org, applied, new Date(until.getTime() - period * DAY_MS), until);
  }, [org, applied, period]);
  const pages = useReceiptPages(first);
  const narrowed = JSON.stringify(applied) !== JSON.stringify(NO_FILTERS);
  // The API filters by an item, one kind and one key, never by a kind alone: Apply waits for
  // the key rather than list every kind under a kind it shows as applied.
  const keyMissing = draft.kind !== "" && !draft.key.trim();
  const set = (change: Partial<ReadFilters>) => setDraft((d) => ({ ...d, ...change }));
  const applyFilters = (f: ReadFilters) => {
    setApplied(f);
    setViewParam("run_id", f.run.trim() || null);
  };
  const apply = (e: FormEvent) => {
    e.preventDefault();
    if (keyMissing) return;
    applyFilters({ ...draft, key: draft.kind ? draft.key : "" });
  };
  const clear = () => {
    setDraft(NO_FILTERS);
    applyFilters(NO_FILTERS);
  };

  return (
    <div>
      <div className="mb-4 flex flex-wrap items-end gap-4">
        <ButtonGroup
          aria-label={words.PERIOD_GROUP}
          options={words.AUDIT_PERIODS}
          selected={String(period)}
          onClick={onPeriod}
        />
      </div>
      <form aria-label={words.READS_FILTERS} onSubmit={apply} className="mb-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Select
            label={words.NAMESPACE_FILTER}
            triggerProps={{ "aria-label": words.NAMESPACE_FILTER }}
            value={draft.namespace || EVERY}
            onSelect={(value) => set({ namespace: value === EVERY ? "" : value })}
          >
            <Select.Item value={EVERY}>{words.EVERY_NAMESPACE}</Select.Item>
            {namespaces.map((ns) => (
              <Select.Item key={ns} value={ns}>
                {ns}
              </Select.Item>
            ))}
          </Select>
          <TextField label={words.READER} value={draft.actor} maxLength={512} onChange={(actor) => set({ actor })} />
          <TextField label={words.PERSON} value={draft.person} maxLength={512} onChange={(person) => set({ person })} />
          <TextField label={words.BOT} value={draft.bot} maxLength={128} onChange={(bot) => set({ bot })} />
          <TextField label={words.SOURCE} value={draft.source} maxLength={128} onChange={(source) => set({ source })} />
          <Select
            label={words.ITEM_KIND}
            triggerProps={{ "aria-label": words.ITEM_KIND }}
            value={draft.kind || EVERY}
            onSelect={(value) => set({ kind: value === EVERY ? "" : value })}
          >
            <Select.Item value={EVERY}>{words.ANY_KIND}</Select.Item>
            {words.RECEIPT_KINDS.map((k) => (
              <Select.Item key={k.value} value={k.value}>
                {k.label}
              </Select.Item>
            ))}
          </Select>
          <TextField
            label={words.ITEM_KEY}
            value={draft.key}
            maxLength={2048}
            // A key reads one item only under its kind.
            disabled={!draft.kind}
            onChange={(key) => set({ key })}
            {...fieldError("reads-item-key-error", keyMissing ? words.ITEM_KEY_NEEDED : null)}
          />
          <TextField
            label={words.REQUEST_ID}
            value={draft.request}
            maxLength={128}
            onChange={(request) => set({ request })}
          />
          <TextField label={words.RUN_ID} value={draft.run} maxLength={128} onChange={(run) => set({ run })} />
        </div>
        <div className="mt-3 flex gap-2">
          <Button type="primary" htmlType="submit" disabled={keyMissing}>
            {words.APPLY_FILTERS}
          </Button>
          <Button type="secondary" htmlType="button" disabled={!narrowed} onClick={clear}>
            {words.CLEAR_FILTERS}
          </Button>
        </div>
      </form>

      <ReceiptPages
        pages={pages}
        sent={first}
        label={words.READS_TABLE}
        pagerLabel={words.READS_PAGES}
        narrowed={narrowed}
        onClear={clear}
        onOpen={setRequest}
      />

      {request && (
        <RequestDrawer
          org={org}
          requestId={request}
          since={first.since ?? ""}
          until={first.until ?? ""}
          onClose={() => setRequest("")}
        />
      )}
    </div>
  );
}

/** One request's receipts: the tab's window and the request id, no other filter, so it lists
 *  each namespace the request read in that the caller administers. Its own pages: closing it
 *  leaves the table where it was. */
function RequestDrawer({
  org,
  requestId,
  since,
  until,
  onClose,
}: {
  org: string;
  requestId: string;
  since: string;
  until: string;
  onClose: () => void;
}) {
  const first = useMemo(
    (): AuditReadsInput => ({ org, request_id: requestId, since, until, limit: PAGE_SIZE }),
    [org, requestId, since, until],
  );
  const pages = useReceiptPages(first);
  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={words.REQUEST_RECEIPTS}
      className="max-w-[1080px]"
      initialFocus="dialog"
    >
      <p className="m-0 mb-3 break-all font-mono text-xs text-text-muted">{requestId}</p>
      <ReceiptPages
        pages={pages}
        sent={first}
        label={words.REQUEST_RECEIPTS}
        pagerLabel={words.REQUEST_RECEIPTS}
        narrowed={false}
      />
    </Modal>
  );
}

/** A query's page and its states: loading, empty, expired, refused, the upgrade line, or the
 *  rows with Previous and Next. */
function ReceiptPages({
  pages,
  sent,
  label,
  pagerLabel,
  narrowed,
  onClear,
  onOpen,
}: {
  pages: Pages;
  sent: AuditReadsInput;
  label: string;
  pagerLabel: string;
  narrowed: boolean;
  onClear?: () => void;
  onOpen?: (requestId: string) => void;
}) {
  const { out, error, loading, index } = pages;
  // A page change puts the focus on the range line, where the new rows start.
  const range = useRef<HTMLParagraphElement>(null);
  const moved = useRef(false);
  useEffect(() => {
    if (moved.current && out) {
      moved.current = false;
      range.current?.focus();
    }
  }, [out]);
  const move = (step: () => void) => {
    moved.current = true;
    step();
  };

  if (error) {
    const failure = failureOf(error, sent);
    if (failure === "rollout") return <p className="m-0 text-sm text-text-muted">{ROLLOUT_LINE}</p>;
    if (failure === "no_admin") return <p className="m-0 text-sm text-text-muted">{words.NO_ADMIN}</p>;
    if (failure === "not_namespace_admin")
      return <p className="m-0 text-sm text-text-muted">{words.NOT_NAMESPACE_ADMIN}</p>;
    if (failure === "expired")
      return (
        <div role="alert" className="flex flex-wrap items-center gap-3">
          <p className="m-0 text-sm">{words.PAGE_EXPIRED}</p>
          <Button type="secondary" htmlType="button" onClick={pages.restart}>
            {words.FIRST_PAGE}
          </Button>
        </div>
      );
    return <ListState kind="error" things="read receipts" error={error} onRetry={pages.retry} />;
  }
  if (loading || !out) return <Loading label={words.LOADING_READS} />;
  const rows = out.rows ?? [];
  if (rows.length === 0 && index === 0)
    return narrowed && onClear ? (
      <ListState kind="filtered" things="read receipts" onClear={onClear} />
    ) : (
      <ListState kind="empty" icon="book" title={words.NO_READS} description={words.NO_READS_DETAIL} />
    );

  const from = index * (sent.limit ?? PAGE_SIZE) + 1;
  const kept = keptLine(sent.since, out);
  // The drawer lists one request: its rows open nothing.
  const columns = onOpen ? pages.columns : pages.columns.filter((c) => c !== "request");
  return (
    <div>
      {out.ignored_args?.includes("run") && (
        <Alert state="warning" size="small" role="status" className="mb-3" text={words.RUN_FILTER_IGNORED} />
      )}
      {kept && <p className="m-0 mb-2 text-xs text-text-muted">{kept}</p>}
      <p ref={range} tabIndex={-1} className="m-0 mb-2 text-xs text-text-muted tabular" aria-live="polite">
        {words.receiptRange(from, from + rows.length - 1)}
        {out.next ? ` ${words.AND_MORE}` : ""}
      </p>
      <Table
        aria-label={label}
        size="sm"
        headers={columns.map((c) => ({ label: words.RECEIPT_COLUMNS[c] }))}
        rows={rows.map((row, i) => receiptRow(row, i, columns, onOpen))}
      />
      <nav aria-label={pagerLabel} className="mt-4 flex justify-end gap-2">
        <Button type="secondary" htmlType="button" disabled={index === 0} onClick={() => move(pages.previous)}>
          {words.PREVIOUS}
        </Button>
        <Button type="secondary" htmlType="button" disabled={!out.next} onClick={() => move(pages.next)}>
          {words.NEXT}
        </Button>
      </nav>
    </div>
  );
}

/** "Receipts are kept for N days; showing from <date>" when the server moved the window's
 *  start up to the oldest receipt it keeps. It rounds a start up to the whole second, so a
 *  move of under a second is no clamp. */
function keptLine(sentSince: string | undefined, out: AuditReadsOutput): string {
  const sent = parseChTime(sentSince);
  const since = parseChTime(out.since);
  const until = parseChTime(out.until);
  if (!sent || !since || !until || since.getTime() - sent.getTime() <= 1000) return "";
  return words.keptFrom(Math.round((until.getTime() - since.getTime()) / DAY_MS), utcDate(out.since));
}

const mono = "break-all font-mono text-xs";

function receiptRow(
  row: ReceiptRow,
  i: number,
  columns: Column[],
  onOpen: ((requestId: string) => void) | undefined,
): TableRowType {
  const cell = (c: Column): TableRowType["items"][number] => {
    switch (c) {
      case "when":
        return { label: <ListTime time={row.ts} quiet className="text-xs text-text-muted" /> };
      case "namespace":
        return { label: <span className={mono}>{row.namespace}</span>, overflowMode: "wrap" };
      case "operation":
        return { label: <span className={mono}>{row.operation}</span>, overflowMode: "wrap" };
      case "item":
        return {
          label: (
            <span className="text-xs">
              {words.receiptKind(row.kind)} <span className={mono}>{row.item_key}</span>
            </span>
          ),
          overflowMode: "wrap",
        };
      case "request":
        return {
          label:
            onOpen && row.request_id ? (
              <Button type="secondary" htmlType="button" onClick={() => onOpen(row.request_id)}>
                {words.OPEN_REQUEST}
              </Button>
            ) : (
              ""
            ),
        };
      default:
        return { label: <span className={mono}>{OPTIONAL[c](row)}</span>, overflowMode: "wrap" };
    }
  };
  return { id: `${row.receipt_id}-${i}`, items: columns.map(cell) };
}
