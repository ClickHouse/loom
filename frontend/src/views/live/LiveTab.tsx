/**
 * Library → Sources → Live: a namespace's live sources, read when the tab opens and every
 * 30 s while it is shown. Every reader sees the list; a namespace admin also sees each
 * source's checklist, pending spec and health, and adds, edits, rotates, checks, approves
 * and removes. A row opens its detail inline from the list row, with no read of its own.
 */
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { listLiveSources, type LiveSourceRow } from "../../api/live";
import { ColumnValue } from "../../components/ColumnValue";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { callReason } from "../../lib/callReason";
import { humanizeError } from "../../lib/errorWords";
import { useVisiblePoll } from "../../lib/hooks";
import { rateWords } from "../../lib/knowledgeSources";
import { breakerLine, EMPTY, LOADING, NOT_SERVED, outcomeTitle, stateLine } from "../../lib/liveSources";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { isOpAbsent } from "../../lib/opAbsent";
import { orgCapLine, outcomeSummary } from "../../lib/sourceHealthWords";
import { useStore } from "../../lib/state";
import { LiveRemoveDialog } from "../../flows/live/LiveRemoveDialog";
import { LiveSourceDialog } from "../../flows/live/LiveSourceDialog";
import { LiveSpecDialog } from "../../flows/live/LiveSpecDialog";
import { LiveSourceDetail, type LiveAction } from "./LiveSourceDetail";

/** How often a shown tab reads the list again: an opened breaker shows within one. */
export const POLL_MS = 30_000;

const ABSENT = "—";
// Every column but Name and State leaves the list below the small breakpoint; the detail
// shows each of them.
const WIDE = "hidden sm:table-cell";

/** The detail's element id, which the Name button controls. */
export const detailId = (name: string) => `live-source-${name}`;

type Dialog =
  | { kind: "add" }
  | { kind: "edit" | "rotate" | "remove"; row: LiveSourceRow }
  | { kind: "spec"; row: LiveSourceRow; approve: boolean };

export function LiveTab({ org, namespace }: { org: string; namespace: string }) {
  // Every read, open row and dialog is one namespace's: another starts the tab over.
  return <NamespaceLive key={JSON.stringify([org, namespace])} org={org} namespace={namespace} />;
}

function NamespaceLive({ org, namespace }: { org: string; namespace: string }) {
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(namespace);
  const admin = callReason("live.source.add", roleRead, whoami, namespace) === null;
  const [rows, setRows] = useState<LiveSourceRow[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [stale, setStale] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  // After one answer, a missing op is a replica of an older build during an upgrade: a
  // failed read, not a server without live sources.
  const served = useRef(false);
  // No read aborts another: a dialog asking whether its call finished needs its own answer.
  // Reads are numbered so a late answer never replaces a newer one in the table, and every
  // read stops when the tab unmounts.
  const unmount = useRef<AbortController | null>(null);
  const started = useRef(0);
  const shown = useRef(0);
  const running = useRef(0);
  const id = { org, namespace };

  /** Read the list; a refresh keeps the rows on a failure. Answers the rows read, or null. */
  const load = useCallback(
    async (refresh: boolean): Promise<LiveSourceRow[] | null> => {
      const signal = unmount.current?.signal;
      const mine = ++started.current;
      running.current += 1;
      if (!refresh) setError(null);
      try {
        const { sources } = await listLiveSources({ org, namespace }, { signal });
        if (signal?.aborted) return null;
        served.current = true;
        if (mine > shown.current) {
          shown.current = mine;
          setRows(sources);
          setError(null);
          setStale(null);
        }
        return sources;
      } catch (e) {
        if (signal?.aborted || mine < shown.current) return null;
        shown.current = mine;
        if (isOpAbsent(e) && !served.current) setAbsent(true);
        else if (refresh && served.current) setStale(e);
        else setError(e);
        return null;
      } finally {
        running.current -= 1;
      }
    },
    [org, namespace],
  );
  useEffect(() => {
    const ctl = new AbortController();
    unmount.current = ctl;
    void load(false);
    return () => ctl.abort();
  }, [load]);
  // A poll reads only after the first answer, keeps the table while it runs, and skips its
  // tick while another read runs.
  useVisiblePoll(() => {
    if (served.current && running.current === 0) void load(true);
  }, POLL_MS);
  const reload = useCallback(() => load(true), [load]);

  const act = (action: LiveAction, row: LiveSourceRow) => {
    if (action === "approve" || action === "set_spec") setDialog({ kind: "spec", row, approve: action === "approve" });
    else setDialog({ kind: action, row });
  };
  const close = () => setDialog(null);
  // A dialog that may have stored something reads the list again as it closes: a spec set
  // and left to approve later, or a remove.
  const closeAndReload = () => {
    setDialog(null);
    void reload();
  };
  const saved = (name: string) => {
    setDialog(null);
    setOpen(name);
    void reload();
  };

  if (absent) return <p className="m-0 text-sm text-text-muted">{NOT_SERVED}</p>;
  const cap = admin ? rows?.[0]?.org_cap : null;
  return (
    <div className="space-y-3">
      {/* Mounted before it has text, so the loading line is announced. */}
      <div role="status" className="text-sm text-text-muted">
        {rows === null && !error ? LOADING : ""}
      </div>
      {admin && (rows !== null || error !== null) && (
        <div>
          <Button type="secondary" htmlType="button" onClick={() => setDialog({ kind: "add" })}>
            Add live source
          </Button>
        </div>
      )}
      {cap != null && <p className="m-0 text-sm">{orgCapLine(cap)}</p>}
      {stale !== null && rows !== null && (
        <p className="m-0 text-xs text-text-muted" role="status">
          {`Couldn't refresh the live sources: ${humanizeError(stale, { bare: true, read: true })}`}{" "}
          <Link component="button" type="button" size="sm" onClick={() => void reload()}>
            Retry
          </Link>
        </p>
      )}
      {error !== null && rows === null && (
        <ListState kind="error" things="live sources" error={error} onRetry={() => void load(false)} />
      )}
      {rows?.length === 0 && <p className="m-0 text-sm text-text-muted">{EMPTY}</p>}
      {rows !== null && rows.length > 0 && (
        <div className="overflow-x-auto">
          <table className="native-table text-sm" aria-label="Live sources">
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col" className={WIDE}>
                  Engine
                </th>
                <th scope="col">State</th>
                <th scope="col" className={WIDE}>
                  Breaker
                </th>
                <th scope="col" className={WIDE}>
                  Outcomes (24 h)
                </th>
                <th scope="col" className={WIDE}>
                  Rate
                </th>
                <th scope="col" className={WIDE}>
                  Last passing check
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <Row
                  key={row.name}
                  row={row}
                  admin={admin}
                  open={open === row.name}
                  onToggle={() => setOpen((o) => (o === row.name ? null : row.name))}
                >
                  <LiveSourceDetail id={id} row={row} admin={admin} reload={reload} onAction={(a) => act(a, row)} />
                </Row>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {dialog?.kind === "add" && (
        <LiveSourceDialog id={id} mode="add" reload={reload} onClose={close} onSaved={saved} />
      )}
      {(dialog?.kind === "edit" || dialog?.kind === "rotate") && (
        <LiveSourceDialog id={id} mode={dialog.kind} row={dialog.row} reload={reload} onClose={close} onSaved={saved} />
      )}
      {dialog?.kind === "spec" && (
        <LiveSpecDialog
          id={id}
          row={dialog.row}
          approve={dialog.approve}
          reload={reload}
          onClose={closeAndReload}
          onApproved={saved}
        />
      )}
      {dialog?.kind === "remove" && (
        <LiveRemoveDialog id={id} row={dialog.row} reload={reload} onClose={closeAndReload} />
      )}
    </div>
  );
}

function Row({
  row,
  admin,
  open,
  onToggle,
  children,
}: {
  row: LiveSourceRow;
  admin: boolean;
  open: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  const breaker = breakerLine(row);
  const rate = rateWords(row.rate);
  return (
    <>
      <tr className="border-t border-border align-top">
        <td>
          <button
            type="button"
            className="inline-flex items-start gap-1 font-mono text-left underline-offset-2 hover:underline"
            aria-expanded={open}
            aria-controls={open ? detailId(row.name) : undefined}
            onClick={onToggle}
          >
            <Icon
              name="chevron-right"
              size="sm"
              aria-hidden="true"
              className={`mt-0.5 shrink-0 ${open ? "rotate-90" : ""}`}
            />
            {row.name}
          </button>
        </td>
        <td className={WIDE}>{row.engine}</td>
        <td className="break-words">{stateLine(row, admin)}</td>
        <td className={WIDE}>
          {breaker ? (
            <>
              {breaker.words}
              {breaker.since && (
                <>
                  {" · since "}
                  <ListTime time={breaker.since} quiet />
                </>
              )}
            </>
          ) : (
            ABSENT
          )}
        </td>
        <td className={WIDE} title={row.outcomes_24h ? outcomeTitle(row.outcomes_24h) : undefined}>
          {row.outcomes_24h ? outcomeSummary(row.outcomes_24h) : ABSENT}
        </td>
        <td className={WIDE}>{row.rate ? <ColumnValue value={rate} /> : ABSENT}</td>
        <td className={WIDE}>{row.check_ok_at ? <ListTime time={row.check_ok_at} quiet /> : ABSENT}</td>
      </tr>
      {open && (
        <tr id={detailId(row.name)}>
          <td colSpan={7} className="bg-surface-2">
            {children}
          </td>
        </tr>
      )}
    </>
  );
}
